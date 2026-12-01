"""Order speech state updates before forwarding them to an audio backend."""
from threading import Lock


class SpeechDucking:
    """A single approved Talk session can renew or release program attenuation.

    An adapter receiving True must make its attenuation expire independently
    of the HTTP service. False requests immediate guarded restoration.
    """

    def __init__(self, set_speaking):
        self._set_speaking = set_speaking
        self._lock = Lock()
        self._session = None
        self._sequence = 0
        self._speaking = False

    def update(self, session, sequence, speaking):
        if type(sequence) is not int or not 1 <= sequence <= 2**31 - 1:
            raise ValueError('Talk ducking requires an ordered speech update.')
        if type(speaking) is not bool:
            raise ValueError('Talk ducking requires a speech state.')
        with self._lock:
            if session != self._session:
                # The caller proves the new session is active. The prior
                # backend lease cannot outlive a missing release packet.
                if self._speaking:
                    self._set_speaking(False)
                self._session = session
                self._sequence = 0
                self._speaking = False
            if sequence <= self._sequence:
                return False
            if speaking or self._speaking:
                self._set_speaking(speaking)
            self._sequence = sequence
            self._speaking = speaking
            return True

    def release(self, session):
        with self._lock:
            if session != self._session or not self._speaking:
                return
            self._set_speaking(False)
            self._speaking = False
