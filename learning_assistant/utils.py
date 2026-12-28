"""
Utils file for learning-assistant.
"""
import copy
import hashlib
import hmac
import json
import logging
import uuid
from datetime import datetime

import requests
from django.conf import settings
from django.utils.translation import get_language
from optimizely import optimizely
from requests.exceptions import ConnectTimeout
from rest_framework import status as http_status

from learning_assistant.constants import LMS_DATETIME_FORMAT
from learning_assistant.toggles import v2_endpoint_enabled

log = logging.getLogger(__name__)


def estimated_message_tokens(message):
    """
    Estimates how many tokens are in a given message.
    """
    chars_per_token = 3.5
    json_padding = 8

    return int((len(message) - message.count(' ')) / chars_per_token) + json_padding


def get_reduced_message_list(prompt_template, message_list):
    """
    If messages are larger than allotted token amount, return a smaller list of messages.
    """
    total_system_tokens = estimated_message_tokens(prompt_template)

    max_tokens = getattr(settings, 'CHAT_COMPLETION_MAX_TOKENS', 16385)
    response_tokens = getattr(settings, 'CHAT_COMPLETION_RESPONSE_TOKENS', 1000)
    remaining_tokens = max_tokens - response_tokens - total_system_tokens

    new_message_list = []
    # use copy of list, as it is modified as part of the reduction
    message_list_copy = copy.deepcopy(message_list)
    total_message_tokens = 0

    while total_message_tokens < remaining_tokens and len(message_list_copy) != 0:
        new_message = message_list_copy.pop()
        total_message_tokens += estimated_message_tokens(new_message['content'])
        if total_message_tokens >= remaining_tokens:
            break

        # insert message at beginning of list, because we are traversing the message list from most recent to oldest
        new_message_list.insert(0, new_message)

    return new_message_list


def create_request_body(prompt_template, message_list, user_id, convo_id):
    """
    Form request body to be passed to the chat endpoint.
    """
    messages = get_reduced_message_list(prompt_template, message_list)

    response_body = {
        'message_list': [{'role': 'system', 'content': prompt_template}] + messages,
    }

    if v2_endpoint_enabled():
        response_body = {
            'client_id': getattr(settings, 'CHAT_COMPLETION_CLIENT_ID', 'edx_olc_la'),
            'system_message': prompt_template,
            'messages': messages,
            'external_id': str(user_id),
        }
        if convo_id:
            response_body['conversation_id'] = convo_id

    return response_body


def create_conversation_history_id(user_id, course_run_id):
    """
    Create a conversation history id for a given user and course run.

    The id is keyed with the CHAT_COMPLETION_CONVERSATION_ID_SECRET setting. It is always the same for a given user,
    course run and secret, and can't be derived without the secret.

    Arguments:
    * user_id: the user's id
    * course_run_id: the course run's id

    Returns:
    * str: the conversation history id, or None if the secret is not configured
    """
    secret = getattr(settings, 'CHAT_COMPLETION_CONVERSATION_ID_SECRET', None)
    if not secret:
        log.warning('CHAT_COMPLETION_CONVERSATION_ID_SECRET is not set, so no conversation id is sent.')
        return None

    convo_hist_seed = json.dumps([str(user_id), str(course_run_id)], separators=(',', ':'))

    digest = hmac.new(secret.encode('utf-8'), convo_hist_seed.encode('utf-8'), hashlib.sha256).digest()

    # Format the first 16 bytes as a UUID, which is the format the chat endpoint is given for this id
    return str(uuid.UUID(bytes=digest[:16], version=4))


def get_chat_response(prompt_template, message_list, user_id, course_run_id):
    """
    Pass message list to chat endpoint, as defined by the CHAT_COMPLETION_API setting.
    """
    completion_endpoint = getattr(settings, 'CHAT_COMPLETION_API_V2', None) if v2_endpoint_enabled() \
        else getattr(settings, 'CHAT_COMPLETION_API', None)
    if completion_endpoint:
        headers = {'Content-Type': 'application/json'}
        connect_timeout = getattr(settings, 'CHAT_COMPLETION_API_CONNECT_TIMEOUT', 1)
        read_timeout = getattr(settings, 'CHAT_COMPLETION_API_READ_TIMEOUT', 15)

        conversation_history_id = (
            create_conversation_history_id(user_id, course_run_id) if v2_endpoint_enabled() else None
        )
        body = create_request_body(prompt_template, message_list, user_id, conversation_history_id)

        try:
            response = requests.post(
                completion_endpoint,
                headers=headers,
                data=json.dumps(body),
                timeout=(connect_timeout, read_timeout)
            )
            chat = response.json()
            response_status = response.status_code
        except (ConnectTimeout, ConnectionError) as e:
            error_message = str(e)
            connection_message = 'Failed to connect to chat completion API.'
            log.error(
                '%(connection_message)s %(error)s',
                {'connection_message': connection_message, 'error': error_message}
            )
            chat = connection_message
            response_status = http_status.HTTP_502_BAD_GATEWAY
    else:
        response_status = http_status.HTTP_404_NOT_FOUND
        chat = 'Completion endpoint is not defined.'

    return response_status, chat


def user_role_is_staff(role):
    """
    Return whether the user role parameter represents that of a staff member.

    Arguments:
    * role (str): the user's role

    Returns:
    * bool: whether the user's role is that of a staff member
    """
    return role in ('staff', 'instructor')


def get_optimizely_variation(user_id, enrollment_mode):
    """
    Return whether or not optimizely experiment is enabled, and which variation a user belongs to.

    Arguments:
    * user_id
    * enrollment_mode

    Returns:
    * {
        'enabled': whether or not experiment is enabled,
        'variation_key': what variation a user is assigned to
      }
    """
    if not getattr(settings, 'OPTIMIZELY_FULLSTACK_SDK_KEY', None):
        enabled = False
        variation_key = None
    else:
        optimizely_client = optimizely.Optimizely(sdk_key=settings.OPTIMIZELY_FULLSTACK_SDK_KEY)
        user = optimizely_client.create_user_context(str(user_id),
                                                     {'lms_language_preference': get_language(),
                                                      'lms_enrollment_mode': enrollment_mode})
        decision = user.decide(getattr(settings, 'OPTIMIZELY_LEARNING_ASSISTANT_TRIAL_EXPERIMENT_KEY', ''))
        enabled = decision.enabled
        variation_key = decision.variation_key

    return {'enabled': enabled, 'variation_key': variation_key}


def parse_lms_datetime(datetime_string):
    """
    Parse an LMS datetime into a timezone-aware, Python datetime object.

    Arguments:
        datetime_string: A string to be parsed.
    """
    if datetime_string is None:
        return None

    try:
        parsed_datetime = datetime.strptime(datetime_string, LMS_DATETIME_FORMAT)
    except ValueError:
        return None

    return parsed_datetime


def extract_message_content(message):
    """
    Extract content from a message response handling both v1 and v2 endpoint formats.

    Args:
        message: The message response from the chat API. Can be:
            - v2 format: List of message objects
            - v1 format: Single message dict with 'content' key
            - Error format: Plain string or other format

    Returns:
        str: The extracted message content, or empty string for empty lists
    """
    if v2_endpoint_enabled() and isinstance(message, list):
        # For v2 endpoint, message is an array - get the last message content
        if len(message) > 0 and isinstance(message[-1], dict):
            return message[-1].get('content', '')
        elif len(message) > 0:
            return str(message[-1])
        else:
            return ''  # Fallback for empty list
    elif isinstance(message, dict) and 'content' in message:
        # For v1 endpoint, message is a dict with content key
        return message['content']
    else:
        # Fallback for other formats (e.g., error strings)
        return str(message)
