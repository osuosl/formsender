"""
WSGI Application

This application listens for a form submission. When a form is submitted, this
application validates and rate-limits the data, formats it into a message, and
creates a ticket in RT via the RT REST2 API. Any uploaded files are attached to
the ticket and declared form fields can be mapped to RT custom fields.
"""

import os
import sys
import werkzeug
import six.moves.urllib.request
import six.moves.urllib.parse
import six.moves.urllib.error
import hashlib
from werkzeug.wrappers import Request, Response
from werkzeug.routing import Map, Rule
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.middleware.shared_data import SharedDataMiddleware
from jinja2 import Environment, FileSystemLoader
from validate_email import validate_email
from datetime import datetime
import logging
import logging.handlers
import conf
import captcha
import time
import json
import textwrap
import rt.common
import rt.rest2

# Redeemed ALTCHA challenges kept in memory per worker process
MAX_SEEN_CHALLENGES = 10000
# Ticket body: answers are wrapped to this many columns, and labelled fields
# the form didn't put in a section go under this one
WRAP_WIDTH = 80
# Lines with a word longer than this, such as an SSH key, aren't wrapped
UNWRAPPED_WORD = 40
DEFAULT_SECTION = ('Information',)


class Forms:
    """
    This class listens for a form submission, checks that the data is valid, and
    sends the form data in a formatted message to the email specified in conf.py
    """
    def __init__(self, controller, logger):
        # Sets up the path to the template files
        template_path = os.path.join(os.path.dirname(__file__), 'templates')
        self.controller = controller
        self.error = None
        # Creates jinja template environment
        self.jinja_env = Environment(loader=FileSystemLoader(template_path),
                                     autoescape=True)
        # When the browser is pointed at the root of the website, call
        # on_form_page
        self.url_map = Map([
            Rule('/', endpoint='form_page'),
            Rule('/server-status', endpoint='server_status'),
            Rule('/altcha', endpoint='altcha'),
            ])
        self.logger = logger

    def dispatch_request(self, request):
        """Evaluates request to decide what happens"""
        adapter = self.url_map.bind_to_environ(request.environ)
        try:
            endpoint, values = adapter.match()
            return getattr(self, 'on_' + endpoint)(request, **values)
        except HTTPException as error:
            self.logger.error('formsender: %s', error)
            return error

    def wsgi_app(self, environ, start_response):
        """
        Starts wsgi_app by creating a Request and Response based on the Request
        """
        request = Request(environ)
        # Cap the total request body so file uploads can't exhaust memory. An
        # oversized body raises RequestEntityTooLarge (413) when form/files are
        # parsed, which dispatch_request returns as an HTTP error.
        request.max_content_length = getattr(conf, 'MAX_CONTENT_LENGTH',
                                             10 * 1024 * 1024)
        response = self.dispatch_request(request)
        return response(environ, start_response)

    def __call__(self, environ, start_response):
        return self.wsgi_app(environ, start_response)

    def on_server_status(self, request):
        """
        Returns an OK on a GET. This is to support health checks by any
        monitoring software on this application
        """
        if request.method == 'GET':
            return Response('OK', status=200)

        # Do not process anything else
        return Response('', status=400)

    def on_altcha(self, request):
        """Issues a fresh ALTCHA challenge for the widget"""
        # Forms live on other origins, so this needs CORS headers, and a
        # challenge must never be cached because each one is single use.
        headers = {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, HEAD, OPTIONS',
            'Access-Control-Allow-Headers': '*',
            'Cache-Control': 'no-store',
        }
        if request.method == 'OPTIONS':
            return Response('', status=204, headers=headers)
        if request.method not in ('GET', 'HEAD'):
            return Response('', status=405, headers=headers)
        if not getattr(conf, 'ALTCHA_HMAC_KEY', None):
            return Response('ALTCHA is not configured', status=404,
                            headers=headers)
        # Minting shares the submission rate limit so a flood of challenges
        # cannot be turned into verification work later
        self.controller.increment_rate()
        if self.controller.is_rate_violation():
            self.logger.warning('formsender: refusing altcha challenge, rate '
                                'limit exceeded')
            return Response('', status=429, headers=headers)
        return Response(json.dumps(captcha.create_altcha_challenge()),
                        mimetype='application/json', headers=headers)

    def on_form_page(self, request):
        """
        Checks for valid form data, creates an RT ticket, returns a redirect
        """
        # Increment rate because we received a request
        self.controller.increment_rate()
        self.controller.pending_challenge = None
        self.error = None
        error_number = self.are_fields_invalid(request)
        if request.method == 'POST' and error_number:
            # Error was found
            return self.handle_error(request, error_number)
        elif request.method == 'POST':
            # No errors
            return self.handle_no_error(request)
        else:
            # Renders error message locally if sent GET request
            self.logger.error('formsender: server received unhandled GET '
                              'request, expected POST request')
            return self.error_redirect()

    def are_fields_invalid(self, request):
        """
        If a field in the request is invalid, sets the error message and returns
        the error number, returns False if fields are valid
        """
        # Sends request to each error function and returns first error it sees
        if not is_valid_email(request):
            self.error = 'Invalid Email'
            error_number = 1
            invalid_option = 'email'
        elif not validate_name(request):
            self.error = 'Invalid Name'
            error_number = 2
            invalid_option = 'name'
        elif (not (is_hidden_field_empty(request) and
                   is_valid_token(request)) or
                not (is_valid_fields_to_join(request))):
            self.error = 'Improper Form Submission'
            error_number = 3
            invalid_option = 'name'
        elif self.controller.is_rate_violation():
            self.error = 'Too Many Requests'
            error_number = 4
            invalid_option = 'name'
        elif not self.is_valid_captcha(request):
            self.error = 'Invalid Captcha'
            error_number = 6
            invalid_option = 'name'
        # This one records the submission, so it has to run last: a rejected
        # submission must not make the sender's corrected retry a duplicate
        elif self.controller.is_duplicate(dedup_message(request)):
            self.error = 'Duplicate Request'
            error_number = 5
            invalid_option = 'name'
        else:
            # If nothing above is true, there is no error
            return False
        # There is an error if it got this far
        self.logger.warning('formsender: received %s: %s from %s',
                            self.error,
                            request.form[invalid_option],
                            request.form['email'])
        return error_number

    def is_valid_captcha(self, request):
        """Verifies the captcha response and logs which provider handled it"""
        valid, provider = captcha.is_valid_captcha(request, self.controller)
        if valid:
            self.logger.debug('formsender: captcha verified by %s', provider)
        return valid

    def handle_no_error(self, request):
        """
        Creates a message and an RT ticket when there is no error, then
        redirects to the provided redirect url
        """
        message = create_msg(request)
        if message:
            self.logger.debug('formsender: name is: %s', message['name'])
            self.logger.debug('formsender: creating ticket from: %s',
                              message['email'])
            # The following are optional fields, so first check that they exist
            # in the message
            if 'send_to' in message and message['send_to']:
                self.logger.debug('formsender: ticket queue: %s',
                                  message['send_to'])
            # Full request, minus the captcha payload and the form's labels
            self.logger.debug('formsender message: %s',
                              {key: value for key, value in message.items()
                               if key not in captcha.FIELDS
                               and key != 'field_labels'})

            attachments = extract_attachments(request)
            for attachment in attachments:
                self.logger.debug('formsender: attaching file: %s',
                                  attachment.file_name)
            custom_fields, cf_sources = extract_custom_fields(request)
            if custom_fields:
                self.logger.debug('formsender: custom fields: %s',
                                  list(custom_fields))
            send_ticket(format_message(message, cf_sources),
                        set_mail_subject(message),
                        send_to_address(message), message['email'],
                        attachments, custom_fields)
            # The ticket exists, so the captcha has been used up
            self.controller.commit_challenge()
            redirect_url = message['redirect']
            return werkzeug.utils.redirect(redirect_url, code=302)
        else:
            return self.error_redirect()

    def handle_error(self, request, error_number):
        """Creates error url and redirects with error query"""
        error_url = create_error_url(error_number, self.error, request)
        return werkzeug.utils.redirect(error_url, code=302)

    def error_redirect(self):
        """Renders local error html file"""
        self.logger.error('formsender: POST request was empty')
        template = self.jinja_env.get_template('error.html')
        return Response(template.render(), mimetype='text/html', status=400)


class Controller:
    """
    Track number of form submissions per second

    __init__
    set_time_diff
    increment_rate
    reset_rate
    is_rate_violation
    """
    def __init__(self):
        # Rate variables
        self.rate = 0
        self.time_diff = 0
        self.start_time = datetime.now()
        # Duplicate-submission check variables
        self.time_diff_hash = 0
        self.start_time_hash = datetime.now()
        self.hash_list = []
        # ALTCHA challenges already redeemed: nonce -> expiry (unix time)
        self.seen_challenges = {}
        self.pending_challenge = None

    def set_time_diff(self, begin_time):
        """Returns time difference between begin_time and now in seconds"""
        time_d = datetime.now() - begin_time
        return time_d.seconds

    # Rate methods
    def increment_rate(self):
        """Increments self.rate by 1"""
        self.rate += 1

    def reset_rate(self):
        """Reset rate to initial values"""
        self.rate = 0
        self.start_time = datetime.now()
        self.time_diff = 0

    def is_rate_violation(self):
        """
        Returns False if rate doesn't violate CEILING in 1 second (no violation)
        and True otherwise (violation)
        """
        self.time_diff = self.set_time_diff(self.start_time)
        if self.time_diff < 1 and self.rate > conf.CEILING:
            return True
        elif self.time_diff > 1:
            self.reset_rate()
        return False

    # Duplicate-submission check methods
    def is_duplicate(self, submission):
        """Calculates a hash from a submission and adds it to the hash list"""
        if conf.DUPLICATE_CHECK_TIME <= 0:
            return False
        # Create a hexidecmal hash of the submission using sha512
        init_hash = hashlib.sha512()
        init_hash.update((str(submission)).encode())
        sub_hash = init_hash.hexdigest()
        # If the time difference is under the limit in settings, check for a
        # duplicate hash in hash_list
        if self.check_time_diff_hash():
            return self.check_for_duplicate_hash(sub_hash)
        # If the time difference is greater than the limit in settings, there is
        # no duplicate since hash_list was reset in check_time_diff_hash
        return False

    def check_time_diff_hash(self):
        """
        Checks time_diff_hash for a value greater than DUPL_CHECK_LIM from
        conf.py
        """
        self.time_diff_hash = self.set_time_diff(self.start_time_hash)
        # If time difference is greater than DUPLICATE_CHECK_TIME, reset the
        # hash list and time variables
        if self.time_diff_hash > (conf.DUPLICATE_CHECK_TIME):  # from conf.py
            self.reset_hash()
            return False
        return True

    def reset_hash(self):
        """Resets hash_list and hash_times"""
        self.hash_list = []
        self.time_diff_hash = 0
        self.start_time_hash = datetime.now()

    def check_for_duplicate_hash(self, sub_hash):
        """
        Checks for a duplicate hash in hash_list
        Returns True if there is a duplicate and False otherwise
        """
        if sub_hash in self.hash_list:
            return True
        # If there is no duplicate, add hash to the list and return False
        self.hash_list.append(sub_hash)
        return False

    # ALTCHA replay check
    def is_replayed_challenge(self, nonce, expires_at):
        """Returns True if this ALTCHA challenge was already redeemed"""
        # Like the rate and duplicate state this lives in one worker process,
        # so a solved challenge can still be spent once per worker.
        self.prune_challenges()
        if nonce in self.seen_challenges:
            return True
        # Held, not spent: a submission that fails later must leave the
        # sender's solved challenge usable on their retry
        self.pending_challenge = (nonce, expires_at)
        return False

    def commit_challenge(self):
        """Marks the checked ALTCHA challenge spent, once a ticket exists"""
        if self.pending_challenge:
            nonce, expires_at = self.pending_challenge
            self.seen_challenges[nonce] = expires_at
            self.pending_challenge = None

    def prune_challenges(self):
        """Drops expired entries, and the oldest if still oversized"""
        now = time.time()
        self.seen_challenges = {seen: expiry for seen, expiry
                                in self.seen_challenges.items()
                                if expiry > now}
        if len(self.seen_challenges) >= MAX_SEEN_CHALLENGES:
            # Bound memory when flooded with distinct challenges
            by_expiry = sorted(self.seen_challenges,
                               key=self.seen_challenges.get)
            for stale in by_expiry[:len(by_expiry) // 2]:
                del self.seen_challenges[stale]


# Standalone/helper functions
def create_app(with_static=True):
    """
    Initializes Controller (controller) and Forms (app) objects, pass
    controller to app to keep track of number of submissions per minute
    """
    # Initiate a logger, once per process
    logger = logging.getLogger('formsender')
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        formatter = logging.Formatter('%(levelname)s %(message)s')
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)

    # Refuse to start without a captcha backend rather than silently accept
    # (or silently reject) every submission
    providers = captcha.check_configuration()
    logger.info('formsender: captcha providers configured: %s',
                ', '.join(providers))
    if getattr(conf, 'DRY_RUN', False):
        logger.warning('formsender: DRY_RUN is set, so tickets are logged '
                       'and not sent to RT')
    elif not getattr(conf, 'RT_TOKEN', None):
        raise RuntimeError('RT_TOKEN is not set; set it, or set DRY_RUN to '
                           'log tickets instead of sending them')

    # Initiate rate/duplicate controller and application
    controller = Controller()
    app = Forms(controller, logger)
    if with_static:
        app.wsgi_app = SharedDataMiddleware(app.wsgi_app, {
            '/static':  os.path.join(os.path.dirname(__file__), 'static')
        })
    # Behind a proxy REMOTE_ADDR is the proxy, which is useless to a captcha
    # verifier, so trust that many X-Forwarded-For hops when told to
    trusted = int(getattr(conf, 'TRUSTED_PROXY_COUNT', 0) or 0)
    if trusted:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=trusted)
    return app


def create_msg(request):
    """Creates the message to be sent in the email"""
    message = dict()
    if request.method == 'POST':
        # Takes the information from the request and puts it into the message
        # dict. request.form cannot be returned directly because it is a
        # multidict.
        for key in request.form:
            message[key] = request.form.get(key)
        # If there is a message, return it, otherwise return None
        if message:
            message['redirect'] = strip_query(message['redirect'])
            return message
        return None
    return None


def dedup_message(request):
    """The submission as the duplicate check sees it"""
    # A captcha response is unique per submission, so leaving it in would make
    # every submission hash differently and no duplicate would ever be found.
    message = create_msg(request) or {}
    # Sorted, because the hash is taken over the string form and the browser
    # decides what order the fields arrive in
    return sorted((key, value) for key, value in message.items()
                  if key not in captcha.FIELDS)


def is_valid_email(request):
    """
    Check that email server exists at request.form['email']
    return the email if it is valid, False if not
    """
    valid_email = validate_email(request.form['email'],
                                 check_mx=False,  # DNS resolution is not reliable
                                 verify=False)  # disabling RCPT is occasionally used to fight spam
    if valid_email:
        return valid_email
    return False


def validate_name(request):
    """
    Make sure request has a 'name' field with more than just spaces return
    stripped name if true, False if not
    """
    name = request.form['name']
    if name.strip():
        return True
    return False


def is_hidden_field_empty(request):
    """Make sure hidden 'last_name' field is empty, return True or False"""
    if request.form['last_name'] == "":
        return True
    return False


def is_valid_token(request):
    """Make sure request's 'token' field matches TOKEN in conf.py"""
    if request.form['token'] == conf.TOKEN:
        return True
    return False


def is_valid_fields_to_join(request):
    """
    Make sure that if request has 'fields_to_join' field, that the specified
    fields to join exist
    """
    if 'fields_to_join' in request.form:
        for field in request.form['fields_to_join'].split(','):
            if field not in request.form and field != 'date':
                return False
    return True


def create_error_url(error_number, message, request):
    """Construct error message and append to redirect url"""
    values = [('error', str(error_number)), ('message', message)]
    query = six.moves.urllib.parse.urlencode(values)
    return request.form['redirect'] + '?' + query


def strip_query(url):
    """Remove query string from a url"""
    return url.split('?', 1)[0]


def format_message(msg, exclude=None):
    """Formats a dict (msg) into a nice-looking string

    Fields named in ``exclude`` (e.g. those already sent as RT custom fields)
    are left out of the body to avoid duplication.
    """
    # Ignore these fields when writing to formatted message
    hidden_fields = ['redirect', 'last_name', 'token', 'op',
                     'name', 'email', 'mail_subject', 'send_to',
                     'fields_to_join_name', 'support', 'ibm_power',
                     'mail_subject_prefix', 'mail_subject_key',
                     'custom_fields', 'field_labels'] + list(captcha.FIELDS)
    if exclude:
        hidden_fields += list(exclude)
    labels = field_labels(msg)
    # Contact information goes at the top, then a summary of the services
    # requested, if the form has any
    blocks = section_headings((), ('Contact',))
    blocks.append('Name:\n' + indent_answer(msg['name']))
    blocks.append('Email:\n' + indent_answer(msg['email']))
    section = ('Contact',)
    summary = requested_sections(msg, labels, hidden_fields)
    if summary:
        blocks += section_headings(section, ('Services requested',))
        blocks.append(summary)
        section = ('Services requested',)

    # If fields_to_join_name specified, add the key, data to the dictionary
    # Otherwise, create fields_to_join key, data and add to dictionary
    if 'fields_to_join' in msg:
        # handle fields_to_join
        fields_to_join = msg['fields_to_join'].split(',')  # list of fields
        joined_data = (':'.join(str(int(time.time())) if field == 'date' else msg[field] for field in fields_to_join))

        # If the fields to join name is specified, and the name does not exist
        # as a key in current msg dictionary
        if 'fields_to_join_name' in msg and msg['fields_to_join_name'] not in msg:
            msg[str(msg['fields_to_join_name'])] = joined_data
        else:
            msg['Fields To Join'] = joined_data
        msg.pop('fields_to_join', None)

    # Fields the form labelled come first, in form order, headed by the
    # label the requester saw and under the sections the form put them in.
    # Questions left blank are left out.
    written = set()
    group = None
    for entry in labels:
        key = entry['name']
        if key not in msg or key.lower() in hidden_fields or key in written:
            continue
        written.add(key)
        if not is_answered(msg[key]):
            continue
        if (entry['section'] or DEFAULT_SECTION) != section:
            blocks += section_headings(section, entry['section'] or DEFAULT_SECTION)
            section = entry['section'] or DEFAULT_SECTION
            group = None
        if entry['opens_section']:
            # A chosen service: its heading says it was requested
            continue
        if entry['group']:
            # Chosen checkbox-group options, listed under the group's label
            if entry['group'] != group:
                blocks.append(label_heading(entry['group']))
                group = entry['group']
            blocks[-1] += '\n' + bullet(entry['label'])
            continue
        group = None
        blocks.append('{}\n{}'.format(label_heading(entry['label']),
                                      indent_answer(msg[key])))

    # Create another dictionary that has lowercase title as key and original
    # title as value
    titles = {}
    for key in msg:
        if key not in written:
            titles[key.lower()] = key

    # Write each formatted key in title case and corresponding message,
    # under the default section
    for key in sorted(titles):
        if key not in hidden_fields and is_answered(msg[titles[key]]):
            if section != DEFAULT_SECTION:
                blocks += section_headings(section, DEFAULT_SECTION)
                section = DEFAULT_SECTION
            blocks.append('{}:\n{}'.format(convert_key_to_title(titles[key]),
                                           indent_answer(msg[titles[key]])))

    return ''.join(block + '\n\n' for block in blocks)


def field_labels(msg):
    """The form's own labels for its fields, in form order

    The website sends a hidden ``field_labels`` field holding a JSON list of
    ``{"name": ..., "label": ...}`` objects built from its form definitions.
    An entry can also carry ``section``, the list of section titles the field
    sits under, outermost first; ``opens_section``, true for a checkbox whose
    section is headed by its own label; and ``group``, the question a
    checkbox-group option belongs to. Each label comes back as a dict with
    all five keys. A missing or malformed list gives no labels, so those
    fields fall back to title-cased field names in alphabetical order.
    """
    try:
        entries = json.loads(msg.get('field_labels') or '[]')
    except ValueError:
        return []
    if not isinstance(entries, list):
        return []
    labels = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name, label = entry.get('name'), entry.get('label')
        if isinstance(name, str) and isinstance(label, str) and label.strip():
            section = entry.get('section')
            if not isinstance(section, list):
                section = []
            group = entry.get('group')
            labels.append({
                'name': name,
                'label': label.strip(),
                'section': tuple(title.strip() for title in section
                                 if isinstance(title, str) and title.strip()),
                'opens_section': entry.get('opens_section') is True,
                'group': group.strip() if isinstance(group, str) else '',
            })
    return labels


def requested_sections(msg, labels, hidden_fields):
    """A list of the sections the requester opened, such as the services
    they chose, with the ones inside each section after a colon"""
    items = []
    for entry in labels:
        key = entry['name']
        if (not entry['opens_section'] or key.lower() in hidden_fields
                or not is_answered(msg.get(key, ''))):
            continue
        outer = entry['section'][:-1]
        if outer and items and items[-1][0] == outer[0]:
            items[-1][1].append(entry['label'])
        else:
            items.append((': '.join(entry['section'][:1] + (entry['label'],))
                          if outer else entry['label'], []))
    return '\n'.join(bullet(label + (': ' + ', '.join(inner) if inner else ''))
                     for label, inner in items)


def section_headings(current, new):
    """Headings for the sections in new that current isn't already in

    A top-level section is underlined; one inside it is set off with dashes.
    """
    same = 0
    while same < min(len(current), len(new)) and current[same] == new[same]:
        same += 1
    headings = []
    for depth, title in enumerate(new[same:], start=same):
        if depth == 0:
            headings.append('{}\n{}'.format(title, '=' * len(title)))
        else:
            headings.append('--- {} ---'.format(title))
    return headings


def indent_answer(value):
    """An answer indented under its heading, each line wrapped to WRAP_WIDTH"""
    lines = str(value).replace('\r\n', '\n').replace('\r', '\n').strip('\n')
    wrapped = []
    for line in lines.split('\n'):
        if any(len(word) > UNWRAPPED_WORD for word in line.split()):
            # Probably an SSH key or a long URL, which must stay copyable
            wrapped.append('    ' + line.rstrip())
        else:
            wrapped += wrap(line, '    ', '    ') or ['']
    return '\n'.join(wrapped)


def bullet(text):
    """A list item, wrapped to WRAP_WIDTH"""
    return '\n'.join(wrap(text, '  - ', '    '))


def wrap(text, first, rest):
    """text wrapped to WRAP_WIDTH, keeping long words such as URLs whole"""
    return textwrap.wrap(text.rstrip(), WRAP_WIDTH, initial_indent=first,
                         subsequent_indent=rest, break_long_words=False,
                         break_on_hyphens=False)


def is_answered(value):
    """Whether a field holds an answer worth showing in the ticket body"""
    return bool(str(value).strip())


def label_heading(label):
    """A form label as a ticket heading: questions keep their question mark,
    anything else ends in a colon"""
    if label.endswith('?'):
        return label
    return label.rstrip('.') + ':'


def convert_key_to_title(snake_case_key):
    """Replace underscores with spaces and convert to title case"""
    return snake_case_key.replace('_', ' ').title()


def set_mail_subject(message):
    """
    Returns a string to be used as a subject in an email, format:

    message['mail_subject_prefix']: message[message['mail_subject_key']
        or
    message['mail_subject_prefix']
        or
    message[message['mail_subject_key']]
        or the default
    'Form Submission'
    """
    mail_subject = ''
    # If mail_subject_prefix exists in the message dict and has content, add
    # it to the mail_subject string. Then check if mail_subject_key also exists
    # and points to valid data and append if necessary.
    if 'mail_subject_prefix' in message and message['mail_subject_prefix']:
        mail_subject += message['mail_subject_prefix']
        if ('mail_subject_key' in message and
                message['mail_subject_key'] and
                message['mail_subject_key'] in message and
                message[message['mail_subject_key']]):
            mail_subject += ": {}".format(message[message['mail_subject_key']])

    # If mail_subject_key is in the message and the field it points to exists,
    # add it to the mail_subject. It is ok if it is an empty string, because
    # it will just be ignored
    elif ('mail_subject_key' in message and
            message['mail_subject_key'] in message):
        mail_subject += message[message['mail_subject_key']]

    # Otherwise mail_subject if it has something or the default
    return mail_subject if mail_subject else 'Form Submission'


def send_to_address(message):
    """
    Returns a string to be used as the address the email is being sent to

    Default is 'support@osuosl.org'
    """
    # If a send to address is included in html form, return its assoc. string
    if 'send_to' in message and message['send_to']:
        return message['send_to']
    # Otherwise, return default
    return 'OSLSupport'


def extract_attachments(request):
    """
    Turn any uploaded files in the request into rt.common.Attachment objects so
    they can be attached to the RT ticket. Files only arrive when the form is
    submitted as multipart/form-data; empty file inputs are skipped.
    """
    attachments = []
    for _, file_storage in request.files.items(multi=True):
        if not file_storage or not file_storage.filename:
            continue
        content = file_storage.read()
        if not content:
            continue
        file_type = file_storage.mimetype or 'application/octet-stream'
        attachments.append(rt.common.Attachment(file_storage.filename,
                                                file_type, content))
    return attachments


def extract_custom_fields(request):
    """
    Build an RT CustomFields dict from a declarative form mapping.

    A hidden ``custom_fields`` field lists ``CFName:form_field`` pairs separated
    by commas, e.g. ``CompanyName:companyname,WorkingGroups:workgroups``. Each
    form field's value(s) are sent to the matching RT custom field; a field with
    multiple values (e.g. a checkbox group) is sent as a list for multi-value
    custom fields.

    Returns a tuple of (custom_fields_dict, set_of_consumed_form_field_names) so
    the consumed fields can be omitted from the ticket body.
    """
    custom_fields = {}
    consumed = set()
    spec = request.form.get('custom_fields', '')
    for item in spec.split(','):
        item = item.strip()
        if not item or ':' not in item:
            continue
        cf_name, field = (part.strip() for part in item.split(':', 1))
        if not cf_name or not field:
            continue
        # The form field is claimed by the mapping, so keep it out of the
        # ticket body even when empty (an unfilled optional field should not
        # show up as a blank line).
        consumed.add(field)
        values = [v for v in request.form.getlist(field) if v != '']
        if not values:
            continue
        custom_fields[cf_name] = values[0] if len(values) == 1 else values
    return custom_fields, consumed


def send_ticket(msg, subject, send_to_queue='General',
                mail_from='noreply@osuosl.org', attachments=None,
                custom_fields=None):
    """Creates ticket and sends to RT"""
    if getattr(conf, 'DRY_RUN', False):
        log_ticket(msg, subject, send_to_queue, mail_from, attachments,
                   custom_fields)
        return
    # Creates connection to REST
    tracker = rt.rest2.Rt(url=conf.URL, token=conf.RT_TOKEN,
                          http_timeout=getattr(conf, 'RT_TIMEOUT', 20))
    ticket_args = {
        'queue': send_to_queue,
        'subject': subject,
        'content': msg,
        'Requestor': mail_from,
    }
    # Only pass attachments/custom fields when present, so the call is unchanged
    # for forms that submit no files or custom fields.
    if attachments:
        ticket_args['attachments'] = attachments
    if custom_fields:
        ticket_args['CustomFields'] = custom_fields
    # Create ticket and send to RT
    tracker.tickets.create(**ticket_args)


def log_ticket(msg, subject, send_to_queue, mail_from, attachments,
               custom_fields):
    """Logs the ticket send_ticket would create, for DRY_RUN"""
    lines = ['DRY_RUN ticket (not sent to RT)',
             'Queue: {}'.format(send_to_queue),
             'Subject: {}'.format(subject),
             'Requestor: {}'.format(mail_from)]
    if custom_fields:
        lines.append('Custom fields: {}'.format(custom_fields))
    for attachment in attachments or []:
        lines.append('Attachment: {}'.format(attachment.file_name))
    lines += ['', msg]
    logging.getLogger('formsender').info('\n'.join(lines))


# Start application
if __name__ == '__main__':  # pragma: no cover
    from werkzeug.serving import run_simple
    # Creates the app
    app = create_app()
    # Starts the listener
    run_simple(conf.HOST, conf.PORT, app, use_debugger=True, use_reloader=True)
