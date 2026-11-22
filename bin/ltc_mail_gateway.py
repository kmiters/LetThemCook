"""Broker request handler for a gateway with an authenticated agent connection."""
from ltc_mail_client import ERRORS, VERSION
from ltc_message_broker import BrokerError, dispatch


def handle(broker, credential, frame):
    """The transport supplies a broker credential after verifying its peer."""
    mailbox = broker.authenticated_address(credential)
    response = {'version': VERSION, 'mailbox': mailbox}
    if (frame.keys() != {'version', 'mailbox', 'request'}
            or type(frame['version']) is not int or frame['version'] != VERSION):
        return dict(response, error='invalid_request')
    if frame['mailbox'] != mailbox:
        return dict(response, error='unauthorized')
    try:
        return dict(response, result=dispatch(broker, credential, frame['request']))
    except BrokerError as error:
        return dict(response, error=str(error) if str(error) in ERRORS else 'endpoint_unavailable')
