"""Text SMS Kenya SMS sending. Credentials come from env: TSMS_API_KEY, TSMS_PARTNER_ID, TSMS_SENDER_ID."""
import logging
import re

import requests
from django.conf import settings

log = logging.getLogger(__name__)

TSMS_URL = 'https://sms.textsms.co.ke/api/services/sendsms/'
TSMS_BULK_URL = 'https://sms.textsms.co.ke/api/services/sendbulk/'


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
    return bool(settings.TSMS_API_KEY) and bool(settings.TSMS_PARTNER_ID)


def send_sms(phone_numbers, message):
    """Send one SMS body to a list of phone numbers (any format). Returns (sent_count, failed_numbers, error)."""
    if not settings.TSMS_API_KEY or not settings.TSMS_PARTNER_ID:
        return 0, [], 'SMS is not configured (TSMS_API_KEY or TSMS_PARTNER_ID missing).'
    numbers = []
    for raw in phone_numbers:
        n = normalize_phone(raw)
        if n and n not in numbers:
            numbers.append(n)
    if not numbers:
        return 0, [], 'No valid phone numbers.'
    shortcode = settings.TSMS_SENDER_ID or 'TextSMS'
    data = {
        'apikey': settings.TSMS_API_KEY,
        'partnerID': settings.TSMS_PARTNER_ID,
        'message': message,
        'shortcode': shortcode,
        'mobile': numbers[0]
    }
    sent = 0
    failed = []
    # Send to each number individually (TextSMS single endpoint)
    for mobile in numbers:
        data['mobile'] = mobile
        try:
            resp = requests.post(TSMS_URL, json=data, timeout=20)
            log.info(f'TSMS response status: {resp.status_code}, body: {resp.text[:500]}')
            if not resp.text:
                failed.append(mobile)
                continue
            payload = resp.json()
            responses = payload.get('responses', [])
            if not responses:
                failed.append(mobile)
                continue
            r = responses[0]
            code = r.get('respose-code')
            if code == 200:
                sent += 1
            else:
                failed.append(mobile)
                log.error(f'TSMS failed for {mobile}: {r.get("response-description", "Unknown error")}')
        except Exception as e:
            log.error('TextSMS request failed: %s', e)
            failed.append(mobile)
    return sent, failed, None
