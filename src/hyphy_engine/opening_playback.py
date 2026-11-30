"""Start the selected opening recording before preparing its handoff.

Runs inside the session's sole OSC worker. A/B stay under that owner while
the existing isolated Deck 3 mailbox measures the opening pair. No model
request, audible-deck scan, speculative transition, or repeated Play occurs.
"""
from contextlib import nullcontext
import copy
import time
import uuid
from hyphy_engine.playback import Action, PlaybackError as BridgeError, as_bool
from hyphy_engine.vdj_mixing import TransitionMixer
from hyphy_engine.background_analysis import SpareLoadIdentityUnconfirmed
from hyphy_engine.preparation_pool import PreparationPool as BackgroundAnalysis
from hyphy_engine import copilot_commands, cue_planner, opening_recovery, tempo_planner
from hyphy_engine.deck_rotation import TWO
from hyphy_engine.catalog import recording_digest
from hyphy_engine.queue_eligibility import preview_tail, QueueEligibilityHeld, skipped_message
from hyphy_engine.recording_availability import PREVIEW_ONLY
from hyphy_engine.track_metadata import repeats_work, work_history


class OpeningHandoffHeld(BridgeError):
    """The opening is confirmed playing, but its next handoff needs evidence."""
    pass


def measured_plan(snapshot, order, measured, current, lead_seconds=28):
    """Fit a future verified exit while leaving the already playing audio alone."""
    evidence={row['id']:copy.deepcopy(row) for row in measured}
    first=evidence[order[0]['id']]
    cadence = snapshot.get('entryCadence')
    entry = snapshot.get('startup') or {}
    if cadence and 'entryBeat' in entry:
        # Keep the measured windows in the plan. Their final feasibility is
        # established after the incoming deck and mixer are actually ready.
        first['cueCandidates'] = [cue for cue in first['cueCandidates'] if cue.get('replayVerified') is True]
        target = entry['entryBeat'] + cadence[0] * current['bpm'] / 60
        opening = copilot_commands.verified_outro(first['cueCandidates'],
            current['beatPosition']+copilot_commands.HANDOFF_LEAD_BEATS, target, 8, allow_bar_shift=True)
        reason = 'Measured exit near the requested first entry interval, pending the incoming deck and mixer readback.'
    else:
        earliest=current['beatPosition']+lead_seconds*current['bpm']/60
        first['cueCandidates']=[c for c in first['cueCandidates'] if c.get('replayVerified') and c['exitBeat']>=earliest]
        if not first['cueCandidates']:
            raise ValueError('The opening track is playing, but no verified exit remains with enough time to prepare the next deck.')
        usable=[c for c in first['cueCandidates'] if c['maxBlendBeats']>=8]
        if not usable:
            raise ValueError('The opening track is playing, but no verified exit supports a handoff.')
        # This candidate supplies the exit only. The playing entry is fixed.
        opening = min(usable,key=lambda c:c['exitBeat'])
        reason = 'Earliest verified exit with time to prepare the incoming deck.'
    tracks=[evidence[t['id']] for t in order]
    report=cue_planner.attach_candidates({'tracks':tracks},
        {t['id']:t['cueCandidates'] for t in tracks},snapshot['secondsPerTrack'],current['bpm'],
        snapshot.get('tempoTargets'),snapshot.get('maxTempoShift',8))
    fixed={'trackId':order[0]['id'],'fromBpm':current['bpm'],'toBpm':current['bpm'],
           'startOffsetBeats':4,'durationBeats':0,'settleBeats':8,
           'maxPitchPercent':snapshot.get('maxTempoShift',8),'reason':'Opening recording is already playing at its observed tempo.'}
    seed={**snapshot,'analysis':report,
          'executionPlan':{'applied':True,'orderIds':[order[0]['id']],'targetBpm':current['bpm'],'tempoSchedule':[fixed]},
          'aiReview':{'decision':'propose','secondsBetweenEntries':snapshot['secondsPerTrack'],
                      'selections':[{'trackId':order[0]['id'],'candidateId':opening['id'],
                                     'reason':reason}],
                      'transitions':[]}}
    prepared=cue_planner.complete_background_queue(seed,order,tracks,
        'Opening music started first; the upcoming handoff uses verified spare-deck measurements.',1,
        tempo_targets=snapshot.get('tempoTargets'))
    prepared['executionPlan']['source']='Operator-requested start; local measured cue planning'
    prepared['aiReview']['source']=prepared['executionPlan']['source']
    # Recompile after setting provenance so the execution identity is reproducible.
    prepared['executionPlan']=cue_planner.compile_plan(prepared['aiReview'],prepared['analysis'],order,
                                                       snapshot['secondsPerTrack'],snapshot['mixStyle'])
    return prepared


def timed_opening_window(prepared, current, actual_entry, interval, fade_beats):
    """Retiming never seeks the opening or shortens the verified fade."""
    try:
        return copilot_commands.retime({**prepared,'index':0},current,fade_beats,
                                       entry_interval=interval,actual_entry=actual_entry)
    except copilot_commands.NoVerifiedHandoff as exc:
        raise OpeningHandoffHeld(str(exc)) from exc


def confirm_started(session, client, deck, track_id, entry_beat):
    """A Play flag alone does not confirm that the native audio clock is running."""
    for _ in range(12):
        session.sleep(.2)
        reading=session.telemetry(client)
        current=reading['decks'][deck-1]
        if not current.get('playing') or current.get('id')!=track_id:
            raise BridgeError('Playback was not confirmed. No second Play was sent.')
        if current['beatPosition']>entry_beat+.05:return reading
    raise BridgeError('Playback was reported but the playhead did not advance. Check the audio output. No second Play was sent.')


def start_and_prepare(session,client,requested,*,startup_id=None):
    from hyphy_engine.vdj_session import RecordingUnavailable,TrackMetadataChanged,number,validate_order
    s=session;snapshot=s.snapshot();order=copy.deepcopy(requested);skipped=[]
    startup={'id':startup_id or uuid.uuid4().hex,'status':'loading','requestedIds':[t['id'] for t in order],
             'requestedAt':time.time(),'skipped':skipped}
    try:
        omission=preview_tail(s.availability,snapshot,order,min(2,len(order)))
        if omission:
            order=validate_order(omission['retainedIds'],omission['tracks'],snapshot.get('maxTempoShift',8),
                                 snapshot['secondsPerTrack'],omission['tempoTargets'])
            snapshot={**snapshot,'tempoTargets':omission['tempoTargets']}
            skipped.extend(omission['skipped'])
    except QueueEligibilityHeld as exc:
        startup.update(status='blocked',failure=exc.failure)
        s.update(startup=copy.deepcopy(startup));raise
    s.update(startup=copy.deepcopy(startup),index=0,transitions=[],activeHandoff=None,
             analysis=None,aiReview=None,executionPlan=None,queuedUpdate=None,phase='loading',
             message='Loading the opening recording. Mix analysis follows playback.')
    if omission:
        s.update(order=order,tempoTargets=snapshot.get('tempoTargets'),lastQueueRepair={'id':uuid.uuid4().hex,'queueRevision':startup['id'],
            'requestedIds':omission['requestedIds'],'retainedIds':omission['retainedIds'],
            'skipped':copy.deepcopy(skipped),'at':time.time(),'basis':'known-provider-preview-only'})
        s.event(skipped_message(skipped),'queue-skipped',skipped=copy.deepcopy(skipped))
    policy=snapshot.get('setlist') or {}
    can_omit=policy.get('allowReorder',True) and not policy.get('lockedIds')
    mixing_only=(snapshot.get('copilot') or {}).get('mode')=='mix'
    pinned=set(snapshot.get('setPins',[]))
    # Only a conclusive missing recording can fall through to the next pick.
    # A load timeout or other uncertain transport result is never retried.
    while order:
        first=order[0]
        try:
            blocked=s.availability.blocked(first['id'])
            if blocked:
                if blocked['code']==PREVIEW_ONLY:
                    failure={'trackId':first['id'],'title':first.get('title','Recording'),
                        'code':PREVIEW_ONLY,'reason':blocked['reason']+' The current or prepared opening pair stays in place.'}
                    startup.update(status='blocked',failure=failure)
                    s.update(startup=copy.deepcopy(startup))
                    raise QueueEligibilityHeld(failure)
                if not can_omit or mixing_only or first['id'] in pinned or len(order)<3:raise BridgeError(blocked['reason'])
                skipped.append(copy.deepcopy(blocked));order.pop(0);continue
            s.availability.require_track(first)
            same=(as_bool(s.read(client, 'loaded', 1)) and
                  s.read(client, 'selection_id', 1)==first['engine']['selection_id'])
            if not same:s.load(client,first,1,reuse_selected=True)
            if as_bool(s.read(client, 'load_error', 1)):raise BridgeError('The opening recording could not be loaded.')
            break
        except RecordingUnavailable as exc:
            s.availability.record(first['id'],'recording-unavailable',str(exc))
            if not can_omit or mixing_only or first['id'] in pinned or len(order)<3:raise
            skipped.append({'trackId':first['id'],'code':'recording-unavailable','reason':str(exc)})
            order.pop(0)
    first=order[0]
    if any(as_bool(s.read(client, 'playing', deck)) for deck in (1,2)):
        raise BridgeError('A deck started manually. The opening start was cancelled.')
    # The opening is the only audible deck. Start at native speed and use
    # the running deck's measured tempo when preparing the first handoff.
    s.execute(client, Action('reset_pitch', 1), Action('key_lock', 1), Action('seek_first_beat', 1))
    s.execute(client, Action('set_crossfader', args=(0,)))
    s.mixer=TransitionMixer(s.q,s.send);s.mixer.initialize_opening(client)
    before=s.telemetry(client)
    if before['crossfader']>.02 or before['decks'][0].get('id')!=first['id'] or any(d.get('playing') for d in before['decks']):
        raise BridgeError('The opening recording and paused mixer could not be confirmed.')
    duration=number(s.read(client, 'duration_ms', 1),1000,86_400_000)/1000
    startup.update(entryBeat=before['decks'][0]['beatPosition'],entrySeconds=before['decks'][0]['position'],
                   openingId=first['id'],targetBpm=number(before['decks'][0]['bpm'],40,300),status='starting')
    s.update(order=order,startup=copy.deepcopy(startup),mixerBaselines=copy.deepcopy(s.mixer.baselines))
    s.availability.require_track(first)
    s.execute(client, Action('start', 1))
    try:t=confirm_started(s,client,1,first['id'],startup['entryBeat'])
    except BridgeError:
        startup['status']='blocked';s.update(startup=copy.deepcopy(startup));raise
    target=number(t['decks'][0]['bpm'],40,300)
    startup.update(status='analyzing',playingAt=time.time(),targetBpm=target,skipped=copy.deepcopy(skipped))
    s.update(startup=copy.deepcopy(startup),startedAt=startup['playingAt'],endedAt=None,phase='playing',
             message=f'Playing {first["title"]}. Preparing the next handoff on muted spare decks.')
    with s.lock:
        s.state['copilot'].update(mode='mix' if s.state['copilot']['mode']=='mix' else 'leading',held=False)
    s.event('Opening recording confirmed playing before audio analysis.','playing',
            secondsToPlayback=startup['playingAt']-startup['requestedAt'])
    initial_incoming=t['decks'][1].get('id')
    committed_ids=[row['id'] for row in order]
    rejected={}
    searched=set()
    isolated_spare = None

    def require_isolated_spare():
        if isolated_spare is None:return
        if s.snapshot().get('resumeBlocked'):
            safe = s.verify_preparation_quarantine(client) == (isolated_spare,)
        else:
            safe = (not as_bool(s.read(client, 'playing', isolated_spare))
                    and not as_bool(s.read(client, 'loaded', isolated_spare)))
        if not safe:
            raise OpeningHandoffHeld('Preparation deck isolation could not be confirmed. The opening keeps playing.')

    def observe():
        s.check()
        require_isolated_spare()
        reading=s.telemetry(client)
        current,incoming=reading['decks'][:2]
        if (current.get('id')!=first['id'] or current.get('playing') is not True or reading['crossfader']>.02
                or incoming.get('playing') is not False or incoming.get('id')!=initial_incoming
                or rejected and any(deck.get('playing') is not False for deck in reading['decks'][2:])):
            raise BridgeError('The opening decks changed. Background preparation yielded to manual control.')
        return current,duration-current['position']

    def require_recovery(successor_id=None):
        try:
            opening_recovery.require_authority(s,snapshot,startup,committed_ids,rejected,successor_id,
                                               isolated_spare=isolated_spare)
        except opening_recovery.OpeningRecoveryHeld as exc:
            raise OpeningHandoffHeld(str(exc)) from exc

    def require_paused_spares():
        require_isolated_spare()
        if s.native_analysis and any(as_bool(s.read(client,'playing',deck)) for deck in (3,4) if deck not in s.decks):
            raise OpeningHandoffHeld('A spare deck is playing. The current opening keeps playing without an automatic handoff.')

    def recover_opening_spare(failed_job):
        nonlocal isolated_spare
        if isolated_spare is not None or s.decks != TWO or failed_job.deck not in (3, 4):
            raise OpeningHandoffHeld('The preparation deck identity is unconfirmed. No repeat Load was sent.')
        require_recovery()
        isolated_spare = failed_job.deck
        s.failed_opening_spare = isolated_spare
        if failed_job.owned:
            s.remember_cleanup_failure('background', failed_job)
        current, _ = observe()
        s.sleep(.12)
        fresh, remaining = observe()
        require_recovery()
        if fresh['beatPosition'] <= current['beatPosition'] + .01 or remaining <= opening_recovery.REPLAN_LEAD_SECONDS:
            raise OpeningHandoffHeld('No verified runway remains to prepare the opening on another deck.')
        s.event(f'Preparation deck {isolated_spare} is isolated. Checking the same recording on the other spare.',
                'analysis', deck=isolated_spare)
        return lambda: require_recovery(failed_job.tracks[0]['id'])

    try:
        direction, semantic_rejection = opening_recovery.provisional_direction(s,snapshot,order)
        needs_successor = semantic_rejection
        while True:
            pair=order[:2] if can_omit else order
            if needs_successor:
                failed = pair[1]
                rejected[failed['id']] = {'fromId':first['id'],'toId':failed['id'],
                    'reason':'The proposed opening successor conflicts with the set direction.'}
            scans = pair[:1] if needs_successor else pair
            job=BackgroundAnalysis(s,startup['id'],scans,s.analysis_cache);s.background_job=job
            if s.native_analysis and s.decks == TWO and isolated_spare is None:
                job.opening_spare_fallback = recover_opening_spare
            if rejected or isolated_spare is not None:
                require_paused_spares()
                job.authorize=lambda: require_recovery(None if needs_successor else pair[1]['id'])
            previous=None
            while not job.done:
                if rejected or isolated_spare is not None:require_recovery()
                _,remaining=observe()
                if remaining<12:raise BridgeError('The opening recording is nearly finished; no unverified handoff was started.')
                job.step(client,remaining)
                progress=job.snapshot();s.update(backgroundAnalysis=progress)
                if progress['message']!=previous:
                    previous=progress['message'];s.event(previous,'analysis')
                s.sleep(.04)
            s.analysis_cache.update(job.cache);job.close(client);s.background_job=None
            if not job.error:
                measured={row['id']:row for row in job.result}
                for track in scans:
                    row=measured[track['id']];track.update(bpm=row['bpm'],camelot=row.get('camelot'),engineChecked=True)
                current,_=observe()
                if abs(current['bpm']-target)>.15:raise BridgeError('Opening tempo changed during analysis. Music keeps playing; the handoff is held.')
                if needs_successor:
                    require_recovery()
                    try:
                        replacement = opening_recovery.successor(s,client,snapshot,startup,committed_ids,order,
                            rejected,measured[first['id']],observe,searched,isolated_spare=isolated_spare,
                            direction=direction)
                    except opening_recovery.OpeningRecoveryHeld as exc:
                        raise OpeningHandoffHeld(str(exc)) from exc
                    if replacement is None:
                        raise OpeningHandoffHeld('The opener is playing. No compatible verified successor was found within its runway.')
                    require_recovery(replacement['id'])
                    order=[first,copy.deepcopy(replacement),*[row for row in order[2:] if row['id']!=replacement['id']]]
                    s.event('Preparing a compatible opening successor on the spare deck.', 'queue',
                            previousId=pair[1]['id'],nextId=replacement['id'])
                    needs_successor = False
                    continue
                targets=snapshot.get('tempoTargets')
                subset={**snapshot,'tempoTargets':[r for r in targets if r['trackId'] in {t['id'] for t in pair}] if targets else targets}
                try:
                    prepared=measured_plan({**subset,'startup':startup},pair,job.result,current)
                except copilot_commands.NoVerifiedHandoff as exc:
                    raise OpeningHandoffHeld(str(exc)) from exc
                except tempo_planner.TempoRouteError as exc:
                    failed=pair[1]
                    if (len(rejected)>=2 or exc.track.get('id')!=failed['id']
                            or not recording_digest(failed['id'],namespace=s.loader.namespace)):
                        raise OpeningHandoffHeld(str(exc)) from exc
                    rejected[failed['id']]={'fromId':first['id'],'toId':failed['id'],'reason':str(exc)}
                    require_recovery()
                    require_paused_spares()
                    try:
                        replacement=opening_recovery.successor(s,client,snapshot,startup,committed_ids,order,
                                                               rejected,measured[first['id']],observe,searched,
                                                               isolated_spare=isolated_spare,direction=direction)
                    except opening_recovery.OpeningRecoveryHeld as changed:
                        raise OpeningHandoffHeld(str(changed)) from changed
                    if replacement is None:
                        raise OpeningHandoffHeld(str(exc)+' No verified compatible successor was found.') from exc
                    require_recovery(replacement['id'])
                    order=[first,copy.deepcopy(replacement),*[row for row in order[2:] if row['id']!=replacement['id']]]
                    s.event('The first measured tempo route did not fit. Preparing another exact successor.',
                            'queue',previousId=failed['id'],nextId=replacement['id'],reason=str(exc))
                    continue
                break
            if rejected or isolated_spare is not None:
                raise OpeningHandoffHeld(job.error)
            if job.analysis_timed_out:
                t=s.telemetry(client)
                if (t['decks'][0].get('id')==first['id'] and t['decks'][0].get('playing')
                        and t['crossfader']<=.02 and not any(deck.get('playing') for deck in t['decks'][1:])):
                    raise OpeningHandoffHeld(job.error)
            # Only this exact conclusive preparation failure can omit a pick.
            # A new preview restriction on the protected opening pair holds;
            # it cannot mask another uncertain Load or authorize a replay.
            unavailable=[r for r in pair[1:] if (failure:=s.availability.blocked(r['id']))
                         and failure['reason']==job.error
                         and failure['code'] in ('recording-unavailable','limited-decoded-audio')]
            if (not can_omit or mixing_only or not unavailable or any(t['id'] in pinned for t in unavailable)
                    or len(order)-len(unavailable)<2):raise BridgeError(job.error)
            for track in unavailable:
                failure=s.availability.blocked(track['id']);skipped.append(copy.deepcopy(failure))
                order=[t for t in order if t['id']!=track['id']]
            startup['skipped']=copy.deepcopy(skipped);s.update(order=order,startup=copy.deepcopy(startup))
            committed_ids=[row['id'] for row in order]
        cue_planner.verify_receipts(prepared['analysis'])
        plan=prepared['executionPlan']
        recovered = bool(rejected) or isolated_spare is not None
        if recovered:require_paused_spares()
        authority=s.preparation_authority(lambda: require_recovery(pair[1]['id'])) if recovered else nullcontext()
        with authority:
            try:s.prepare_deck(client,pair[1],2,plan['tempoSchedule'][1]['fromBpm'],cue=plan['selections'][1])
            except TrackMetadataChanged as exc:
                pair,prepared=s.refresh_key_plan({**s.snapshot(),**prepared,'order':pair,
                    'executionPlan':{**plan,'applied':True}},exc.track,1)
                plan=prepared['executionPlan']
                s.prepare_deck(client,pair[1],2,plan['tempoSchedule'][1]['fromBpm'],cue=plan['selections'][1],checked=exc.track)
        t=s.telemetry(client)
        if (t['decks'][0].get('id')!=first['id'] or not t['decks'][0].get('playing') or t['crossfader']>.02
                or t['decks'][1].get('id')!=pair[1]['id'] or t['decks'][1].get('playing')):
            raise BridgeError('Opening pair was not confirmed; no handoff was started.')
        if recovered:require_paused_spares()
        plan['applied']=True
        if cadence:=snapshot.get('entryCadence'):
            window=timed_opening_window(prepared,t['decks'][0],startup,cadence[0],plan['transitions'][0]['fadeBeats'])
        else:
            window=cue_planner.execution_window(plan['selections'][0],t['decks'][0]['beatPosition'],plan['transitions'][0]['fadeBeats'])
            window.update(entryBeat=startup['entryBeat'],entrySeconds=startup['entrySeconds'],
                          segmentBeats=window['endBeat']-startup['entryBeat'])
        startup.update(status='ready',preparedAt=time.time(),skipped=copy.deepcopy(skipped))
        if rejected:
            startup['openingSuccessorRecovery' if semantic_rejection else 'measuredRouteRecovery']={'orderIds':[row['id'] for row in order],'rejected':list(rejected.values())}
        edition_omissions = []
        with s.lock:
            s.check()
            live = s.state
            if ((live.get('startup') or {}).get('id') != startup['id']
                    or [row['id'] for row in live['order']] != committed_ids or live.get('queuedUpdate')):
                raise OpeningHandoffHeld('The upcoming queue changed during opening preparation. The new queue stays in place.')
            if recovered:require_recovery(pair[1]['id'])
            live_policy = live['setlist']
            sources = live_policy['sourceById']
            current_ids = {row['id'] for row in pair}
            policy = {**live_policy,'sourceById':{tid:source for tid,source in sources.items() if tid in current_ids}}
            if rejected:
                policy['sourceById'].setdefault(pair[1]['id'],'planner')
            future = None
            deferred = []
            tail = order[len(pair):]
            if tail and live.get('entryCadence') and live.get('rollingQueue') and can_omit and not targets and (
                    live_policy['allowReorder'] and not live_policy['lockedIds']):
                pins = set(live.get('setPins', ()))
                history = work_history([*pair, *(row for row in tail if sources.get(row['id']) == 'operator' or row['id'] in pins)])
                first_next = next((i for i, row in enumerate(tail)
                                   if sources.get(row['id']) == 'operator' or row['id'] in pins
                                   or not repeats_work(row, history)), len(tail))
                edition_omissions = [{'trackId':row['id'],'title':row['title'],'code':'duplicate-work-edition',
                                      'reason':'Another recording of this work is already in the set.'}
                                     for row in tail[:first_next]]
                tail = tail[first_next:first_next+1]
                deferred = [{**row,'queueSource':sources.get(row['id'],'planner')}
                            for row in order[len(pair)+first_next+1:]]
                if edition_omissions:
                    startup['timedEditionOmission'] = {'omittedIds':[row['trackId'] for row in edition_omissions],
                        'retainedIds':[row['id'] for row in [*pair,*tail,*deferred]]}
                    startup['skipped'].extend(edition_omissions)
            if tail:
                future={'id':uuid.uuid4().hex,'tracks':copy.deepcopy([*pair,*tail]),'protectedIds':[t['id'] for t in pair],
                        'status':'needs-analysis','reason':'Continue the selected session after the opening pair.',
                        'prepared':None,'mixTransitions':None,'tempoTargets':targets,
                        'startId':startup['id'],'skipped':copy.deepcopy(startup['skipped']),
                        'sourceById':copy.deepcopy(sources)}
            s.update(order=pair,**prepared,queuedUpdate=future,timedContinuation=deferred,setlist=policy,startup=copy.deepcopy(startup),
                     tempoTargets=subset['tempoTargets'],mixPlans=plan['transitions'],
                     backgroundAnalysis={**job.snapshot(),'status':'ready','message':'Opening handoff verified. Music has continued playing.'})
            checked={t['id']:t for t in pair}
            s.state['candidates']=[copy.deepcopy(checked.get(t['id'],t)) for t in s.state['candidates']]
        if edition_omissions:
            s.event('Skipped alternate editions of works already in the set.', 'queue-skipped', skipped=edition_omissions)
        s.event('Opening handoff verified without stopping or seeking the playing deck.','queue-ready')
        return pair,plan,t,window
    except OpeningHandoffHeld:
        with s.lock:
            if (s.state.get('startup') or {}).get('id') == startup['id']:
                startup['status']='handoff-held';s.update(startup=copy.deepcopy(startup))
        raise
    except SpareLoadIdentityUnconfirmed as exc:
        with s.lock:
            if (s.state.get('startup') or {}).get('id') == startup['id']:
                startup['status']='handoff-held';s.update(startup=copy.deepcopy(startup))
        raise OpeningHandoffHeld(str(exc)) from exc
    except Exception:
        startup['status']='blocked';s.update(startup=copy.deepcopy(startup));raise
