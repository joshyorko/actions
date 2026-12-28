"""Exercise the installed adapter with a real Python 3.14+ imaplib on a socket pair."""

import imaplib
import socket
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from actions.inbound_email import Imap


def serve(peer):
    with peer, peer.makefile("rb") as reader:
        peer.sendall(b"* PREAUTH fixture ready\r\n")
        for command, reply in (
            (b"CAPABILITY", b"* CAPABILITY IMAP4rev1 IDLE\r\n"),
            (b"EXAMINE INBOX", b"* 0 EXISTS\r\n* OK [UIDVALIDITY 7] epoch\r\n"),
            (b"IDLE", b"+ idling\r\n* 1 EXISTS\r\n"),
            (b"LOGOUT", b"* BYE offline\r\n"),
        ):
            tag, request = reader.readline().rstrip().split(b" ", 1)
            assert request == command
            peer.sendall(reply)
            if command == b"IDLE":
                assert reader.readline() == b"DONE\r\n"
            peer.sendall(tag + b" OK complete\r\n")


def main():
    client, peer = socket.socketpair()
    client.settimeout(5)
    peer.settimeout(5)

    class OfflineIMAP(imaplib.IMAP4):
        def _create_socket(self, timeout):
            return client

    with ThreadPoolExecutor(1) as pool:
        server = pool.submit(serve, peer)
        adapter = Imap(session=OfflineIMAP())
        try:
            adapter.wait("INBOX", 2, Event())
        finally:
            adapter.close()
        server.result(timeout=5)
    print("IMAP read-only select, IDLE wake, DONE and logout passed")


if __name__ == "__main__":
    main()
