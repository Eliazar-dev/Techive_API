"""Infobip SMS sending. Credentials come from env: INFOBIP_API_KEY, INFOBIP_SENDER_ID."""
import logging
import re

import requests
from django.conf import settings

log = logging.getLogger(__name__)

INFOBIP_URL = f'{settings.INFOBIP_BASE_URL}/sms/2/text'


def normalize_phone(raw):
    """Turn '0712 345 678', '712345678', '+254712345678' into '254712345678'. Returns '' if unusable."""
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
    return digits


def sms_configured():
    return bool(settings.INFOBIP_API_KEY)


def send_sms(phone_numbers, message):
    """Send one SMS body to a list of phone numbers (any format). Returns (sent_count, failed_numbers, error)."""
    if not settings.INFOBIP_API_KEY:
        return 0, [], 'SMS is not configured (INFOBIP_API_KEY missing).'
    numbers = []
    for raw in phone_numbers:
        n = normalize_phone(raw)
        if n and n not in numbers:
            numbers.append(n)
    if not numbers:
        return 0, [], 'No valid phone numbers.'
    sender_id = settings.INFOBIP_SENDER_ID or 'InfoSMS'
    messages = [{'from': sender_id, 'to': n, 'text': message} for n in numbers]
    try:
        resp = requests.post(INFOBIP_URL, json={'messages': messages},
                           headers={'Authorization': f'App {settings.INFOBIP_API_KEY}', 'Content-Type': 'application/json'},
                           timeout=20)
        log.info(f'Infobip response status: {resp.status_code}, body: {resp.text[:500]}')
        if not resp.text:
            return 0, numbers, f'SMS gateway returned empty response (status {resp.status_code})'
        payload = resp.json()
        if resp.status_code != 200:
            err = payload.get('requestError', {}).get('serviceException', {}).get('textId', str(payload))
            log.error(f'Infobip rejected SMS: {err}')
            return 0, numbers, f'SMS gateway error: {err}'
        sent = 0
        failed = []
        for m in payload.get('messages', []):
            status = m.get('status', {})
            group = status.get('groupName', '')
            if group in ('PENDING', 'DELIVERED', 'OK'):
                sent += 1
            else:
                failed.append(m.get('to', ''))
                log.error(f'Infobip failed for {m.get("to")}: {status.get("description", "Unknown error")}')
        return sent, failed, None
    except Exception as e:
        log.error('Infobip request failed: %s', e)
        return 0, numbers, f'SMS gateway error: {e}'
