"""M-Pesa STK Push integration using Safaricom Daraja API (Till Number / Buy Goods)."""
import base64
import datetime
import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.request

from django.conf import settings

log = logging.getLogger(__name__)

DARAJA_BASE = 'https://api.safaricom.co.ke'


class MpesaError(Exception):
    pass


def configured():
    return bool(settings.MPESA_CONSUMER_KEY and settings.MPESA_CONSUMER_SECRET and settings.MPESA_PASSKEY)


def _call(method, path, body=None, auth_token=None):
    req = urllib.request.Request(
        DARAJA_BASE + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={'Authorization': f'Bearer {auth_token}' if auth_token else None,
                 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode())
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        raise MpesaError(f'Could not reach M-Pesa API: {e}') from e
    if isinstance(data, dict) and data.get('errorMessage'):
        raise MpesaError(data.get('errorMessage') or 'M-Pesa API error.')
    return data


def get_auth_token():
    """Get OAuth access token from Daraja."""
    creds = f'{settings.MPESA_CONSUMER_KEY}:{settings.MPESA_CONSUMER_SECRET}'
    encoded = base64.b64encode(creds.encode()).decode()
    req = urllib.request.Request(
        f'{DARAJA_BASE}/oauth/v1/generate?grant_type=client_credentials',
        headers={'Authorization': f'Basic {encoded}'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode())
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        raise MpesaError(f'Could not get auth token: {e}') from e
    return data.get('access_token')


def _business_shortcode():
    """Shortcode sent as BusinessShortCode (from Daraja approval) and used in the password."""
    return settings.MPESA_BUSINESS_SHORTCODE or settings.MPESA_SHORTCODE or settings.MPESA_TILL_NUMBER


def _party_b():
    """PartyB: the Till number for Buy Goods, or the PayBill shortcode."""
    if settings.MPESA_TRANSACTION_TYPE == 'CustomerBuyGoodsOnline':
        return settings.MPESA_TILL_NUMBER or settings.MPESA_SHORTCODE or _business_shortcode()
    return _business_shortcode()


def generate_password():
    """Generate password for STK Push (Base64 of BusinessShortCode + passkey + timestamp)."""
    timestamp = datetime.datetime.now().strftime('%Y%m%d%H%M%S')
    password_str = f'{_business_shortcode()}{settings.MPESA_PASSKEY}{timestamp}'
    password = base64.b64encode(password_str.encode()).decode()
    return password, timestamp


def stk_push(phone, amount, reference, description=''):
    """Initiate STK Push to customer's phone.
    phone: format 254712345678
    amount: in KSh (whole number)
    reference: transaction reference
    description: transaction description (max 100 chars)
    """
    if not configured():
        raise MpesaError('M-Pesa is not configured. Add MPESA_CONSUMER_KEY, MPESA_CONSUMER_SECRET, and MPESA_PASSKEY.')
    phone = ''.join(str(phone).split())
    if phone.startswith('+'):
        phone = phone[1:]
    if phone.startswith('0'):
        phone = '254' + phone[1:]
    if not phone.startswith('254'):
        phone = '254' + phone
    if len(phone) != 12:
        raise MpesaError('Invalid phone number format. Use 254712345678')
    password, timestamp = generate_password()
    auth_token = get_auth_token()
    payload = {
        'BusinessShortCode': _business_shortcode(),
        'Password': password,
        'Timestamp': timestamp,
        'TransactionType': settings.MPESA_TRANSACTION_TYPE,
        'Amount': int(amount),
        'PartyA': phone,
        'PartyB': _party_b(),
        'PhoneNumber': phone,
        'CallBackURL': f'{settings.API_URL}/api/mpesa/callback/',
        'AccountReference': reference[:12],
        'TransactionDesc': description[:100] or 'Payment'
    }
    try:
        data = _call('POST', '/mpesa/stkpush/v1/processrequest', payload, auth_token)
    except MpesaError as e:
        log.error(f'M-Pesa STK Push failed: {e}')
        raise
    return data


def validate_callback(raw_body, signature):
    """Validate M-Pesa callback signature."""
    if not settings.MPESA_PASSKEY:
        return False
    expected = hmac.new(settings.MPESA_PASSKEY.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
