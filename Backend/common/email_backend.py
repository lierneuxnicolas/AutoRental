from copy import copy
from email.utils import parseaddr

from django.core.mail.backends.smtp import EmailBackend as SMTPEmailBackend


def _real_recipients(addresses):
    return [
        address
        for address in addresses
        if parseaddr(address)[1].rpartition("@")[2].lower().rstrip(".")
        != "demo.test"
    ]


class EmailBackend(SMTPEmailBackend):
    def send_messages(self, email_messages):
        deliverable = []
        for message in email_messages or ():
            filtered = copy(message)
            filtered.to = _real_recipients(message.to)
            filtered.cc = _real_recipients(message.cc)
            filtered.bcc = _real_recipients(message.bcc)
            if filtered.recipients():
                deliverable.append(filtered)
        return super().send_messages(deliverable)
