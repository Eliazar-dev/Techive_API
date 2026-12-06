"""Africa's Talking SMS sending. Credentials come from env: AT_API_KEY, AT_USERNAME, AT_SENDER_ID."""
import logging
import re

import requests
from django.conf import settings

log = logging.getLogger(__name__)

AT_URL = 'https://api.africastalking.com/version1/messaging'


def normalize_phone(raw):
    """Turn '0712 345 678', '712345678', '+254712345678' into '+254712345678'. Returns '' if unusable."""
    digits = re.sub(r'\D', '', raw or '')
    if not digits:
        return ''
    if digits.startswith('00'):
        digits = digits[2:]
    if digits.startswith('254'):
        pass
    elif digits.startswith('0'):
        digits = '254' + digits[1:]
    elif digits.startswith(('7', '1')) and len(digits) == 9:
        digits = '254' + digits
    else:
        return ''
    if len(digits) != 12:
        return ''
    return '+' + digits


def sms_configured():
    return bool(settings.AT_API_KEY)


def send_sms(phone_numbers, message):
    """Send one SMS body to a list of phone numbers (any format). Returns (sent_count, failed_numbers, error)."""
    if not settings.AT_API_KEY:
        return 0, [], 'SMS is not configured (AT_API_KEY missing).'
    numbers = []
    for raw in phone_numbers:
        n = normalize_phone(raw)
        if n and n not in numbers:
            numbers.append(n)
    if not numbers:
        return 0, [], 'No valid phone numbers.'
    data = {'username': settings.AT_USERNAME, 'to': ','.join(numbers), 'message': message}
    if settings.AT_SENDER_ID:
        data['from'] = settings.AT_SENDER_ID
    try:
        resp = requests.post(AT_URL, headers={'apiKey': settings.AT_API_KEY, 'Accept': 'application/json'},
                             data=data, timeout=20)
        log.info(f'AT response status: {resp.status_code}, body: {resp.text[:500]}')
        if not resp.text:
            return 0, numbers, f'SMS gateway returned empty response (status {resp.status_code})'
        payload = resp.json()
    except Exception as e:
        log.error('Africa\'s Talking request failed: %s', e)
        return 0, numbers, f'SMS gateway error: {e}'
    if resp.status_code != 201:
        err = payload.get('SMSMessageData', {}).get('Message', str(payload))
        log.error('Africa\'s Talking rejected SMS: %s', err)
        return 0, numbers, f'SMS gateway error: {err}'
    recipients = payload.get('SMSMessageData', {}).get('Recipients', [])
    failed = [r.get('number', '') for r in recipients if str(r.get('status', '')).upper() not in ('SUCCESS', 'PENDING')]
    return len(numbers) - len(failed), failed, None
