"""The listener server: the live events, and announcements.

Copyright (C) 2025-2026 Ga Hing Woo (Jiaxing Hu)

This file is part of EzySpeech.

EzySpeech is free software: you can redistribute it and/or modify it under
the terms of the GNU Affero General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option)
any later version. Two additional terms apply under section 7: the author
attribution in the about dialog must be preserved, and no trademark rights
are granted. See LICENSE and TRADEMARK.md.

EzySpeech is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
details.
"""

import re

from app.user.core import *  # noqa: F401,F403  (one namespace, split by subject)
from app import demo  # noqa: E402
from app.core import edition  # noqa: E402

# ──────────────────────────────────────────
# WebSocket Events with Security
# ──────────────────────────────────────────
@socketio.on('connect')
def handle_connect():
    """Handle client connection with validation"""
    # Priority: Get client_id from query params (sent by client), then cookies
    client_id = request.args.get('client_id')
    client_type = request.args.get('type', 'user')  # 'user' or 'admin'
    
    if not client_id:
        # Fallback to cookies if query param not provided
        if hasattr(request, 'cookies'):
            client_id = request.cookies.get('_client_id')
    
    # If still no client_id, generate one (fallback)
    if not client_id:
        client_id = f"browser_{secrets.token_hex(16)}"
        logger.warning(f"No client_id provided, generated fallback: {client_id}")

    # Validate client_type to a known whitelist; anything else is treated
    # as 'user'. Prevents callers from injecting arbitrary type strings
    # via the query string and ending up in unexpected branches.
    if client_type not in ('user', 'admin', 'caption'):
        logger.warning(f"Unknown client_type '{client_type}' from {client_id}, defaulting to 'user'")
        client_type = 'user'

    client_key = f"client:{client_id}"
    client_ip = get_real_ip()

    # Room scope for this client (validated; defaults to 'main')
    room_id = normalize_room_id(request.args.get('room'))
    room_state = _room(room_id)

    logger.info(f"Socket.IO connect attempt from {client_ip} (Client: {client_id}, Type: {client_type}, Room: {room_id}, SID: {request.sid})")

    if is_client_blocked(client_key):
        security_logger.warning(f"Blocked client attempted WebSocket: {client_key}")
        logger.error(f"Connection rejected: Client {client_key} is blocked")
        return False

    from flask_socketio import join_room as _join_room

    # Counted, with an earlier socket of the same phone forgotten (a reload),
    # and known by its sid for the cleanup when it goes. Only user-type
    # clients count as listeners.
    listener_joined(room_id, client_key, request.sid, client_type)

    if client_type == 'user':
        _join_room(f'room:{room_id}')
        logger.info(
            f"User client connected: {client_ip} (Client: {client_id}, Room: {room_id}, "
            f"SID: {request.sid}, Room listeners: {len(room_state['listeners'])}, "
            f"Total listeners: {_all_listener_count()})"
        )
    elif client_type == 'caption':
        # Caption overlay clients join the room so they receive broadcasts
        _join_room(f'room:{room_id}')
        logger.info(f"Caption client connected: {client_ip} (Client: {client_id}, Room: {room_id}, SID: {request.sid})")

    elif client_type == 'admin':
        logger.info(f"Admin client connected: {client_ip} (Client: {client_id}, SID: {request.sid})")

    # Notify client that history is available via HTTP API (pagination)
    # Don't send all history via WebSocket - use HTTP API for better performance
    # Generate and send short-lived API session token for pagination
    api_token = create_api_token(request.sid)
    emit('ready', {
        'status': 'connected',
        'message': 'Use /api/translations to fetch paginated history',
        'api_token': api_token,
        'room_id': room_id,
        # Translations arrive as line_translated for the language announced
        # with reading_language.
        'server_translation': True,
    })

    # ── Feature 1: broadcast live viewer count to admins of this room ────
    if client_type == 'user':
        room_count = len(room_state['listeners'])
        total_count = _all_listener_count()
        payload = {'count': room_count, 'room_id': room_id, 'total': total_count}
        socketio.emit('clients_update', payload, room=f'admin:{room_id}')
        socketio.emit('clients_update', payload, room='admins')  # legacy compat

    return True

@socketio.on('disconnect')
def handle_disconnect(reason=None, sid=None):
    """A socket has gone: forget it, and tell the consoles the new count.

    Socket.IO gives the reason it went ("transport close", "client
    disconnect"); the heartbeat sweep calls this itself with the sid of a
    listener that went quiet. Taking the reason as the sid, as this did, left
    every socket counted until the sweep, and a console's never released."""
    sid_used = sid if sid is not None else request.sid
    
    gone = client_left(sid_used)
    client_type = gone.get('client_type')
    room_id = gone.get('room_id', DEFAULT_ROOM_ID)
    if not gone:
        # Usually a reloaded phone's old socket, forgotten when the new one came.
        logger.info(f"Disconnect: SID {sid_used} was already forgotten")
    elif client_type == 'user':
        logger.info(
            f"User client disconnected: SID {sid_used} from {gone['client_key']} "
            f"(Room: {room_id}, Total listeners: {_all_listener_count()})"
        )
    else:
        logger.info(f"Admin client disconnected: SID {sid_used} from {gone['client_key']}")

    # The microphone this console held, now free
    if gone.get('released'):
        socketio.emit(
            'recording_state',
            {'room_id': room_id, 'recording': None},
            room=f'admin:{room_id}',
        )
        logger.info(f"[RECORDING] auto-released room '{room_id}' on admin disconnect")

    # ── Feature 1: broadcast updated viewer count to admins of the room ───
    if client_type == 'user':
        rs = _rooms.get(room_id)
        room_count = len(rs['listeners']) if rs else 0
        payload = {'count': room_count, 'room_id': room_id, 'total': _all_listener_count()}
        socketio.emit('clients_update', payload, room=f'admin:{room_id}')
        socketio.emit('clients_update', payload, room='admins')

@socketio.on('heartbeat')
def handle_heartbeat():
    """Client keepalive — update last-seen timestamp."""
    heartbeat(request.sid)


def _heartbeat_cleanup_loop():
    """Background greenlet: evict user clients that stopped sending heartbeats.

    A client is considered gone if no heartbeat arrived within
    HEARTBEAT_TIMEOUT seconds.  This catches browsers that close
    without triggering a clean WebSocket close (e.g. mobile sleep,
    Cloudflare Tunnel keepalive masking the real disconnect).
    """
    HEARTBEAT_TIMEOUT = 45   # seconds — 3× client interval (15 s)
    CHECK_INTERVAL   = 15   # how often we scan
    while True:
        concurrency.sleep(CHECK_INTERVAL)
        for sid in stale_sids(HEARTBEAT_TIMEOUT):
            logger.info(f"[HEARTBEAT] Evicting stale user SID {sid} (no heartbeat for >{HEARTBEAT_TIMEOUT}s)")
            # Trigger the same cleanup path as a normal disconnect
            try:
                handle_disconnect(sid=sid)
            except Exception as _e:
                logger.warning(f"[HEARTBEAT] Cleanup error for {sid}: {_e}")


@socketio.on('reading_language')
def handle_reading_language(data):
    """A screen says which language it reads in, or that it needs none
    (transcription mode, or reading the spoken language)."""
    from flask_socketio import join_room, leave_room
    sid = request.sid
    mapping = sid_to_client_key.get(sid)
    if not mapping or mapping[1] != 'user':
        return
    lang = (data or {}).get('lang') if isinstance(data, dict) else None
    lang = str(lang).strip().lower() if lang else None
    if lang and not _READING_LANG.match(lang):
        return
    room_id = _sid_room(sid)
    previous, lang = set_reading(sid, room_id, lang)
    if previous == lang:
        return
    if previous:
        leave_room(_reading_room(room_id, previous))
    if lang:
        join_room(_reading_room(room_id, lang))


@socketio.on('admin_connect')
def handle_admin_connect(data):
    """Handle admin connection with validation"""
    if not data or not isinstance(data, dict):
        emit('admin_connected', {'success': False, 'error': 'Invalid data'})
        return

    token = data.get('token')
    requested_room = normalize_room_id(data.get('room'))

    if not auth_enabled():
        set_admin_session(request.sid, 'admin', requested_room)
        from flask_socketio import join_room
        join_room('admins')
        join_room(f'admin:{requested_room}')
        # Send room-scoped history
        emit('history', history_snapshot(requested_room))
        emit('admin_connected', {
            'success': True, 'role': 'admin', 'channel': requested_room,
            'display_name': 'Admin', 'room_id': requested_room,
        })
        return

    if not token:
        emit('admin_connected', {'success': False, 'error': 'No token'})
        return

    decoded = validate_jwt_token(token)
    if decoded:
        # Prefer explicit room in payload; fall back to JWT channel; then default
        room_id = normalize_room_id(
            data.get('room') or decoded.get('channel') or DEFAULT_ROOM_ID
        )
        set_admin_session(request.sid, decoded['username'], room_id)
        from flask_socketio import join_room
        join_room('admins')
        join_room(f'admin:{room_id}')
        # Send room-scoped history
        emit('history', history_snapshot(room_id))
        emit('translation_health', get_translation_service().health_summary())
        emit('admin_connected', {
            'success':      True,
            'role':         decoded.get('role', 'admin'),
            'channel':      room_id,
            'room_id':      room_id,
            'display_name': decoded.get('display_name', decoded['username']),
        })
        logger.info(f"Admin connected: {decoded['username']} ({decoded.get('role', 'admin')}/room={room_id}) from {get_real_ip()}")
    else:
        emit('admin_connected', {'success': False, 'error': 'Invalid token'})


@socketio.on('admin_switch_room')
def handle_admin_switch_room(data):
    """Allow an authenticated admin to switch the room they broadcast into."""
    if not is_admin(request.sid):
        emit('error', {'message': 'Unauthorized'})
        return
    if not data or not isinstance(data, dict):
        emit('error', {'message': 'Invalid data'})
        return
    new_room = normalize_room_id(data.get('room'))
    info = admin_sessions.get(request.sid)
    if not isinstance(info, dict):
        info = {'username': info or 'admin', 'room_id': DEFAULT_ROOM_ID}
    old_room = normalize_room_id(info.get('room_id'))
    if old_room == new_room:
        emit('room_switched', {'success': True, 'room_id': new_room, 'changed': False})
        return
    from flask_socketio import leave_room, join_room
    leave_room(f'admin:{old_room}')
    join_room(f'admin:{new_room}')
    set_admin_session(request.sid, info.get('username') or 'admin', new_room)
    # Make sure target room state exists and send its history
    emit('history', history_snapshot(new_room))
    emit('room_switched', {'success': True, 'room_id': new_room, 'changed': True})
    logger.info(f"[ROOM-SWITCH] {_admin_username(request.sid)}: {old_room} -> {new_room}")


@socketio.on('new_transcription')
def handle_new_transcription(data):
    """Handle new transcription with validation
    
    Support two modes:
    - is_final=False: Send interim result for real-time display (no storing)
    - is_final=True: Send final result with translation (store in history)
    """
    if not is_admin(request.sid):
        emit('error', {'message': 'Unauthorized'})
        disconnect()
        return

    if not data or not isinstance(data, dict):
        emit('error', {'message': 'Invalid data'})
        return

    raw_text = sanitize_text(data.get('text', ''), max_length=5000)
    if not raw_text:
        return

    is_final = data.get('is_final', True)  # Default to final for backward compatibility
    temp_id = data.get('temp_id')  # Temporary ID to link interim->final results
    if edition.DEMO:
        # The demo says its script and nothing else, and the translations
        # are its own: none comes in with the line.
        if not demo.accepts(raw_text, bool(is_final)):
            emit('error', {'message': 'The demo edition says only its own lines', 'code': 'demo_only'})
            return
        data = dict(data, translated=None, language=demo.SOURCE,
                    confidence=None)
        if temp_id is not None and not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', str(temp_id)):
            temp_id = None
    room_id = _admin_room(request.sid)

    if not is_final:
        interim_data = {
            'temp_id': temp_id,
            'text': raw_text,
            'timestamp': local_now().strftime('%H:%M:%S'),
            'source_language': data.get('language', 'en')[:10],
            'confidence': data.get('confidence'),
            'is_interim': True,
            'room_id': room_id,
        }
        note_interim(room_id, raw_text)
        # Broadcast to listeners in this room only
        socketio.emit('realtime_transcription', interim_data,
                      room=f'room:{room_id}', skip_sid=[request.sid])
        logger.debug(f"[INTERIM] room={room_id} {len(raw_text)} chars (temp_id: {temp_id})")
    else:
        translation_data = {
            'id': None,  # Will be assigned by add_translation()
            'temp_id': temp_id,
            'timestamp': local_now().strftime('%H:%M:%S'),
            'original': raw_text,
            'corrected': raw_text,
            'translated': data.get('translated'),
            'is_corrected': False,
            'source_language': data.get('language', 'en')[:10],
            'confidence': data.get('confidence'),
        }

        # Translating starts the moment the line has its number; the line is
        # sent once its Bible references are found, and written after.
        translation_data = add_translation(
            translation_data, room_id=room_id,
            on_numbered=lambda line: concurrency.spawn_n(_push_translations, room_id, line))
        # Emit to listeners in this room only
        socketio.emit('new_translation', translation_data,
                      room=f'room:{room_id}', skip_sid=[request.sid])
        # Echo back to the sending admin for confirmation
        emit('transcription_confirmed', translation_data)
        logger.info(f"[FINAL] room={room_id} ID={translation_data.get('id')}")

def _translation_health_loop():
    """Tells the consoles how translation is going: when it changes, and every
    minute while it is not well, so one opened later hears of it too."""
    last_state, last_sent = 'ok', 0.0
    while True:
        concurrency.sleep(10)
        try:
            health = get_translation_service().health_summary()
        except Exception as exc:                # never the reason the server stops
            logger.warning(f"Translation health unavailable: {exc}")
            continue
        now = time.time()
        if health['state'] != last_state or (health['state'] != 'ok' and now - last_sent > 60):
            socketio.emit('translation_health', health, room='admins')
            last_state, last_sent = health['state'], now


@socketio.on('cancel_interim')
def handle_cancel_interim(data):
    """The console's recogniser let go of words it had sent as interim, with
    no final line to replace them (it stopped, or restarted on silence or a
    network blip): the screens showing them are told to take them off."""
    if not is_admin(request.sid):
        return
    temp_id = (data or {}).get('temp_id') if isinstance(data, dict) else None
    if not isinstance(temp_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', temp_id):
        return
    room_id = _admin_room(request.sid)
    socketio.emit('interim_cancelled', {'temp_id': temp_id, 'room_id': room_id},
                  room=f'room:{room_id}', skip_sid=[request.sid])


@socketio.on('correct_translation')
def handle_correct_translation(data):
    """Handle translation correction with validation"""
    if edition.DEMO:                     # nothing new to translate
        emit('error', {'message': 'Not in the demo edition', 'code': 'demo_only'})
        return
    if not is_admin(request.sid):
        emit('error', {'message': 'Unauthorized'})
        disconnect()
        return

    if not data or not isinstance(data, dict):
        emit('error', {'message': 'Invalid data'})
        return

    translation_id = data.get('id')
    corrected_text = sanitize_text(data.get('corrected_text', ''), max_length=5000)

    if not isinstance(translation_id, int) or translation_id < 0:
        emit('error', {'message': 'Invalid ID'})
        return

    if not corrected_text:
        emit('error', {'message': 'Empty correction'})
        return

    # Find translation by ID within the admin's room
    room_id = _admin_room(request.sid)
    # Re-detect Bible references in the corrected text so the panel updates
    # if the admin fixed a transcription error into a proper Bible citation.
    new_refs = None
    if bible_detector is not None:
        try:
            new_refs = bible_detector.detect_and_lookup(corrected_text) or []
        except Exception:
            new_refs = None  # keep original refs on failure

    def correct(line):
        line['corrected'] = corrected_text
        line['is_corrected'] = True
        # Translations of the old wording are no longer this line's.
        line.pop('translations', None)
        if new_refs is not None:
            line['bible_refs'] = new_refs

    target_item = update_line(room_id, translation_id, correct)
    if target_item is None:
        emit('error', {'message': 'Translation not found (may have been removed from history)'})
        return

    # Persist correction to DB (after the sending, in order)
    if db is not None:
        db_write(lambda: db.update_correction(
            room_id, translation_id, corrected_text, True,
            bible_refs=target_item.get('bible_refs'),
            full_item=target_item,
        ))

    socketio.emit('translation_corrected', target_item, room=f'room:{room_id}')
    socketio.emit('translation_corrected', target_item, room=f'admin:{room_id}')
    concurrency.spawn_n(_push_translations, room_id, target_item)
    logger.info(f"[CORRECTED] room={room_id} ID {translation_id}")
    emit('correction_success', {'id': translation_id})

@socketio.on('clear_history')
def handle_clear_history():
    """Handle clear history with authorization (scoped to admin's room)"""
    if not is_admin(request.sid):
        emit('error', {'message': 'Unauthorized'})
        disconnect()
        return

    room_id = _admin_room(request.sid)
    clear_room(room_id)
    # Off the live screens only: the lines stay in the database for the
    # transcript of the service they were said in, and the room goes on
    # numbering after them. Deleting a service is in the console's Services.
    if db is not None:
        db_write(db.clear_live, room_id)
    socketio.emit('history_cleared', {'room_id': room_id}, room=f'room:{room_id}')
    socketio.emit('history_cleared', {'room_id': room_id}, room=f'admin:{room_id}')
    logger.info(f"[CLEARED] room={room_id} by {_admin_username(request.sid)}")

@socketio.on('import_transcription')
def handle_import_transcription(data):
    """Handle import of transcriptions from JSON file"""
    if edition.DEMO:                     # nothing new to translate
        emit('error', {'message': 'Not in the demo edition', 'code': 'demo_only'})
        return
    if not is_admin(request.sid):
        emit('error', {'message': 'Unauthorized'})
        disconnect()
        return

    if not data or not isinstance(data, dict):
        emit('error', {'message': 'Invalid data'})
        return

    # Validate required fields
    required_fields = ['original', 'corrected']
    for field in required_fields:
        if field not in data:
            emit('error', {'message': f'Missing required field: {field}'})
            return

    # Sanitize and prepare import data
    translation_data = {
        'id': data.get('id'),  # Use provided ID if available
        'timestamp': data.get('timestamp', local_now().strftime('%H:%M:%S')),
        'original': sanitize_text(data.get('original', ''), max_length=5000),
        'corrected': sanitize_text(data.get('corrected', ''), max_length=5000),
        'translated': data.get('translated'),
        'is_corrected': data.get('is_corrected', False),
        'source_language': data.get('language', 'imported')[:10],
        'confidence': data.get('confidence', 0.95)
    }

    # Validate after sanitization
    if not translation_data['original'] or not translation_data['corrected']:
        emit('error', {'message': 'Original and corrected text cannot be empty'})
        return

    # Add to history (scoped to admin's room)
    room_id = _admin_room(request.sid)
    translation_data = add_translation(
        translation_data, room_id=room_id,
        on_numbered=lambda line: concurrency.spawn_n(_push_translations, room_id, line))

    # Broadcast to clients in the admin's room
    socketio.emit('new_translation', translation_data, room=f'room:{room_id}')
    socketio.emit('new_translation', translation_data, room=f'admin:{room_id}')
    logger.info(f"[IMPORTED] room={room_id} ID={translation_data['id']} from {_admin_username(request.sid)}")

@socketio.on('delete_items')
def handle_delete_items(data):
    """Handle deletion of multiple items with authorization"""
    if not is_admin(request.sid):
        emit('error', {'message': 'Unauthorized'})
        disconnect()
        return

    if not data or not isinstance(data, dict):
        emit('error', {'message': 'Invalid data'})
        return

    if edition.DEMO:                     # the demo's lines stay as said
        emit('error', {'message': 'Not in the demo edition', 'code': 'demo_only'})
        return

    item_ids = data.get('ids', [])
    if not isinstance(item_ids, list):
        emit('error', {'message': 'Invalid IDs format'})
        return

    if not item_ids:
        emit('error', {'message': 'No items to delete'})
        return

    # Scope deletion to the admin's own room
    room_id = _admin_room(request.sid)
    deleted_count = len(remove_lines(room_id, item_ids))

    # Persist deletion
    if db is not None:
        db_write(lambda: db.delete_ids(item_ids, room_id=room_id))

    # Broadcast deletion to all connected clients in this room
    socketio.emit('items_deleted', {'ids': item_ids, 'room_id': room_id}, room=f'room:{room_id}')
    socketio.emit('items_deleted', {'ids': item_ids, 'room_id': room_id}, room=f'admin:{room_id}')
    logger.info(f"[DELETED] room={room_id} {deleted_count} item(s) by {_admin_username(request.sid)}")
    emit('deletion_success', {'deleted_count': deleted_count})

# ──────────────────────────────────────────
# Feature 2: Announcement Broadcast
# ──────────────────────────────────────────
@socketio.on('send_announcement')
def handle_send_announcement(data):
    """Broadcast a short announcement to all connected user clients.

    Payload: {text: str, duration: int (ms, 0 = sticky), type: str}
    """
    if not is_admin(request.sid):
        emit('error', {'message': 'Unauthorized'})
        return
    if edition.DEMO:                     # an announcement is text of its own
        emit('error', {'message': 'Not in the demo edition', 'code': 'demo_only'})
        return

    if not data or not isinstance(data, dict):
        emit('error', {'message': 'Invalid data'})
        return

    raw_text = sanitize_text(data.get('text', ''), max_length=300)
    if not raw_text:
        emit('error', {'message': 'Announcement text is empty'})
        return

    duration = int(data.get('duration', 10000))
    # Clamp: 0 = sticky (no auto-dismiss), otherwise 3 s – 5 min
    if duration != 0:
        duration = max(3000, min(300000, duration))

    ann_type = data.get('type', 'info')
    if ann_type not in ('info', 'warning', 'success', 'danger'):
        ann_type = 'info'

    payload = {
        'text':      raw_text,
        'duration':  duration,
        'type':      ann_type,
        'sender':    _admin_username(request.sid),
        'timestamp': local_now().strftime('%H:%M:%S'),
    }
    # Broadcast to clients in the admin's room (skip the sender)
    room_id = _admin_room(request.sid)
    payload['room_id'] = room_id
    socketio.emit('announcement', payload, room=f'room:{room_id}', skip_sid=[request.sid])
    emit('announcement_sent', {'success': True, 'text': raw_text})
    logger.info(f"[ANNOUNCEMENT] room={room_id} '{raw_text[:60]}' by {_admin_username(request.sid)}")


@socketio.on_error_default
def default_error_handler(e):
    """Handle WebSocket errors"""
    security_logger.error(f"WebSocket error from {get_real_ip()}: {str(e)[:200]}")
    disconnect()
