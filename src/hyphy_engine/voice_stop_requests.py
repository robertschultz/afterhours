"""Recent Talk Stop outcomes derived from the playback worker's receipts."""
from hashlib import sha256
import time


WAIT_SECONDS = 12
HISTORY_LIMIT = 24
MESSAGES = {
    'pending': 'Stopping the music. Waiting for deck confirmation.',
    'confirmed': 'Music stopped. The decks are paused.',
    'unconfirmed': 'The deck pause could not be confirmed for this request.',
    'superseded': 'A newer playback request replaced this Stop.',
}
PLAYBACK_STARTING = ('loading', 'playing', 'mixing')
START_REQUEST_ACTIVE = ('choosing', 'preparing', 'starting', 'playing')


def run_scope(session):
    startup = session.get('startup') or {}
    return session.get('id'), session.get('startedAt'), startup.get('id'), session.get('startRequestId')


class VoiceStopRequests:
    """Keep request metadata private and expose only the exact conversational outcome."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.requests = {}
        self.current_id = None

    def __contains__(self, message_id):
        return message_id in self.requests

    def begin(self, message_id, session, playback_request, *, after=None):
        digest = sha256(message_id.encode('utf-8', errors='surrogatepass')).hexdigest()
        generation = session.get('transportGeneration')
        admission = (after or {}).get('admission')
        if admission and admission != session.get('admission') and admission[:2] == (digest, generation):
            _, _, generation, admitted = admission
        else:
            admitted = self.clock()
            admission = None
        self.requests[message_id] = {
            'scope': run_scope(session),
            'generation': generation,
            'phase': session.get('phase'),
            'heldSolo': ((session.get('startup') or {}).get('status')=='playback-held'
                         and session.get('phase')=='takeover'),
            'startId': (playback_request or {}).get('id'),
            'priorReceipt': session.get('voiceStop'),
            'digest': digest,
            'admittedAt': admitted if admission else None,
            'deadline': admitted + WAIT_SECONDS,
            'observedIdle': False,
            'status': 'pending',
        }
        self.current_id = message_id
        if len(self.requests) > HISTORY_LIMIT:
            self.requests.pop(next(iter(self.requests)))

    def snapshot(self, session, playback_request, *, message_id=None):
        current = self.requests.get(self.current_id)
        if current is not None:
            self.reconcile(session, playback_request or {}, current)
        if message_id is None:
            message_id = self.current_id or next(reversed(self.requests), None)
        request = self.requests.get(message_id)
        if request is None:
            return None
        owned = message_id == self.current_id
        status = request['status'] if owned else 'superseded'
        return {'id': message_id, 'status': status, 'message': MESSAGES[status], 'current': owned}

    def reconcile(self, session, playback_request, request):
        phase = session.get('phase')
        active = session.get('active') is True
        idle = session.get('active') is False
        status = request['status']
        start_replaced = (playback_request.get('id') != request['startId']
                          and playback_request.get('status') in START_REQUEST_ACTIVE)
        run_restarted = active and ((request['observedIdle'] and phase in PLAYBACK_STARTING)
                                    or (phase == 'loading' and request['phase'] != 'loading'))
        if (run_scope(session) != request['scope'] or session.get('transportGeneration') != request['generation']
                or start_replaced or run_restarted):
            self.current_id = None
        elif status == 'pending':
            receipt = session.get('voiceStop')
            confirmation = session.get('confirmation')
            session_id, started, startup_id, direct_id = request['scope']
            if (idle and phase == 'stopped' and receipt and receipt != request['priorReceipt']
                  and confirmation and confirmation[:2] == (request['digest'], request['generation'])
                  and request['admittedAt'] is not None and request['admittedAt'] <= confirmation[2] < request['deadline']
                  and (started is not None or request.get('heldSolo') is True and receipt.get('basis')=='held-solo-opening')
                  and startup_id and direct_id is None
                  and receipt.get('source') == 'voice' and receipt.get('status') == 'paused'
                  and receipt.get('requestIdDigest') == request['digest']
                  and (receipt.get('sessionId'), receipt.get('startedAt'), receipt.get('startupId'))
                      == (session_id, started, startup_id)
                  and session.get('endedAt') is not None and receipt.get('endedAt') == session['endedAt']):
                request['status'] = 'confirmed'
            elif idle or self.clock() >= request['deadline']:
                request['status'] = 'unconfirmed'
        request['observedIdle'] = request['observedIdle'] or idle
