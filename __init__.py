bl_info = {
    "name": "EasyBlend",
    "author": "EasyBlend Protocol",
    "version": (9, 6, 0),
    "blender": (4, 0, 0),
    "location": "View3D > Sidebar > EasyBlend",
    "description": "Flawless raw binary syncing with strict UID enforcement, auto-garbage collection, and thread-safe queues.",
    "category": "Development",
}

import bpy
import socket
import ssl
import threading
import queue
import json
import base64
import os
import struct
import tempfile
import time
import uuid
import hashlib
import datetime
import zlib
from urllib.parse import urlparse

# =================================================================
# 1. CORE CONFIGURATION, STATE CACHING & LOGGING
# =================================================================
DEBUG_MODE = True

def terminal_log(category, msg, detail=""):
    if not DEBUG_MODE:
        return
    current_time = datetime.datetime.now().strftime('%H:%M:%S.%f')[:-3]
    if detail:
        print(f"[{current_time}] [EasyBlend] [{category}] {msg} | {detail}")
    else:
        print(f"[{current_time}] [EasyBlend] [{category}] {msg}")

class SyncState:
    def __init__(self):
        self.ws = None
        self.is_host = False
        self.local_username = f"User_{uuid.uuid4().hex[:4]}"
        self.room_id = ""
        
        # Network queues
        self.in_queue = queue.Queue()
        self.out_queue = queue.Queue()
        
        # FIFO Task Queue for thread-safe main thread operations
        self.sync_task_queue = queue.Queue()
        
        # Status Flags
        self.is_downloading = False
        self.is_uploading = False
        self.is_applying_sync = False
        
        self.total_chunks = 1
        self.received_chunks = 0
        self.expected_hash = ""
        self.file_buffer = {}
        
        # Tracking & Caching
        self.uid_cache = {}               
        self.object_outbox = {}           
        self.action_queue = queue.Queue() 
        self.spawn_immunity = {} 
        self.network_update_immunity = {} 
        
        self.incoming_object_buffers = {} 
        self.active_users = {}
        self.ui_logs = ["System Initialized. Engine Ready."]
        self.disconnect_reason = "No connection."

    @property
    def is_syncing(self):
        return self.is_downloading or self.is_uploading or self.is_applying_sync or not self.sync_task_queue.empty()

    def log(self, msg):
        timestamp = datetime.datetime.now().strftime('%H:%M:%S')
        self.ui_logs.append(f"[{timestamp}] {msg}")
        if len(self.ui_logs) > 7:
            self.ui_logs.pop(0)

STATE = SyncState()

def trigger_ui_update():
    """ Safely tags areas for redraw in the main thread ONLY. """
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {'VIEW_3D', 'UI'}:
                area.tag_redraw()

def force_object_mode():
    if bpy.context.mode != 'OBJECT':
        try:
            for window in bpy.context.window_manager.windows:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        with bpy.context.temp_override(window=window, area=area):
                            bpy.ops.object.mode_set(mode='OBJECT')
                        return
        except Exception as e:
            terminal_log("MODE ERROR", f"Failed to force mode: {e}")

def get_temp_file(suffix=".blend"):
    return os.path.join(tempfile.gettempdir(), f"eb_v96_{uuid.uuid4().hex[:8]}{suffix}")

def ensure_uids():
    """ Enforces strict, unique UIDs. Automatically catches and fixes Shift+D copied UIDs. """
    count = 0
    current_time = time.time()
    known_uids = set()
    
    for obj in list(bpy.data.objects):
        try:
            uid = obj.get("eb_uid")
            is_duplicate = False
            
            if uid:
                if uid in known_uids:
                    is_duplicate = True
                elif uid in STATE.uid_cache and STATE.uid_cache[uid] != obj:
                    is_duplicate = True
                    
            if not uid or is_duplicate:
                uid = str(uuid.uuid4())
                obj["eb_uid"] = uid
                obj["eb_change_id"] = str(uuid.uuid4())
                obj["eb_owner"] = STATE.local_username
                STATE.spawn_immunity[uid] = current_time 
                count += 1
                
            known_uids.add(uid)
            STATE.uid_cache[uid] = obj

            if obj.parent and "eb_uid" in obj.parent:
                obj["eb_parent_uid"] = obj.parent["eb_uid"]
            elif obj.parent is None and "eb_parent_uid" in obj:
                del obj["eb_parent_uid"]
        except (ReferenceError, RuntimeError):
            pass

    known_col_uids = set()
    for col in list(bpy.data.collections):
        try:
            uid = col.get("eb_uid")
            is_dup = False
            if uid:
                if uid in known_col_uids:
                    is_dup = True
            if not uid or is_dup:
                uid = str(uuid.uuid4())
                col["eb_uid"] = uid
                col["eb_change_id"] = str(uuid.uuid4())
                col["eb_owner"] = STATE.local_username
                count += 1
            known_col_uids.add(uid)
        except (ReferenceError, RuntimeError):
            pass

    if count > 0:
        terminal_log("UID", f"Assigned unique persistent UUIDs to {count} data-blocks.")

def stamp_collection_maps(objects_list):
    for obj in objects_list:
        try:
            _ = obj.name
            col_uids = [col.get("eb_uid") for col in bpy.data.collections if col.get("eb_uid") and obj.name in col.objects]
            if col_uids:
                obj["eb_col_map"] = ",".join(col_uids)
        except (ReferenceError, RuntimeError):
            pass

def clean_object_data(obj):
    """ Deep cleans an object by completely unlinking it before memory removal. """
    try:
        if not obj:
            return
        try:
            name = obj.name
            if name not in bpy.data.objects:
                return
        except (ReferenceError, RuntimeError):
            return
            
        # Aggressively unlink from scenes and collections
        for col in bpy.data.collections:
            if name in col.objects:
                col.objects.unlink(obj)
        try:
            if name in bpy.context.scene.collection.objects:
                bpy.context.scene.collection.objects.unlink(obj)
        except Exception:
            pass
            
        data = obj.data
        bpy.data.objects.remove(obj, do_unlink=True)
        
        if data and data.users == 0:
            if isinstance(data, bpy.types.Mesh):
                bpy.data.meshes.remove(data)
            elif isinstance(data, bpy.types.Curve):
                bpy.data.curves.remove(data)
            elif isinstance(data, bpy.types.Light):
                bpy.data.lights.remove(data)
            elif isinstance(data, bpy.types.Camera):
                bpy.data.cameras.remove(data)
            elif isinstance(data, bpy.types.Armature):
                bpy.data.armatures.remove(data)
            elif isinstance(data, bpy.types.Material):
                bpy.data.materials.remove(data)
    except Exception as e:
        terminal_log("CLEANUP ERROR", str(e))

def relink_hierarchy_and_parents(new_objects, new_collections):
    uid_to_obj = {}
    for o in bpy.data.objects:
        try:
            u = o.get("eb_uid")
            if u:
                uid_to_obj[u] = o
        except (ReferenceError, RuntimeError):
            pass

    uid_to_col = {}
    for c in bpy.data.collections:
        try:
            u = c.get("eb_uid")
            if u:
                uid_to_col[u] = c
        except (ReferenceError, RuntimeError):
            pass
    
    for col in new_collections:
        if col:
            try:
                if col.name not in bpy.context.scene.collection.children:
                    already_linked = any(col.name in p_col.children for p_col in bpy.data.collections)
                    if not already_linked:
                        bpy.context.scene.collection.children.link(col)
            except Exception:
                pass

    for obj in new_objects:
        if not obj:
            continue
        try:
            parent_uid = obj.get("eb_parent_uid")
            if parent_uid and parent_uid in uid_to_obj:
                obj.parent = uid_to_obj[parent_uid]

            linked_to_collection = False
            col_map = obj.get("eb_col_map", "")
            
            if col_map:
                for cuid in col_map.split(","):
                    if cuid in uid_to_col:
                        target_col = uid_to_col[cuid]
                        if obj.name not in target_col.objects:
                            target_col.objects.link(obj)
                            linked_to_collection = True
            
            if not linked_to_collection:
                is_linked = any(obj.name in c.objects for c in bpy.data.collections) or (obj.name in bpy.context.scene.collection.objects)
                if not is_linked:
                    bpy.context.scene.collection.objects.link(obj)
        except Exception:
            pass

def get_full_hierarchy(start_obj):
    """ Traversing engine to grab absolute root and all recursive children to prevent fragmentation. """
    if not start_obj: 
        return set()
    
    hierarchy = set()
    
    # 1. Traverse up to find the absolute root
    root = start_obj
    while root.parent:
        root = root.parent
        
    # 2. Traverse down to capture the entire unified structure
    def collect_recursive(o):
        hierarchy.add(o)
        for child in o.children:
            collect_recursive(child)
            
    collect_recursive(root)
    return hierarchy

# =================================================================
# 2. NETWORK LAYER
# =================================================================
class WebSocketCore:
    def __init__(self, url, room, username):
        if url.startswith("ws://"):
            self.url = url.replace("ws://", "http://", 1)
            self.use_ssl = False
        elif url.startswith("wss://"):
            self.url = url.replace("wss://", "https://", 1)
            self.use_ssl = True
        else:
            self.url = f"https://{url}" if not url.startswith("http") else url
            self.use_ssl = True
            
        parsed = urlparse(self.url)
        self.host = parsed.hostname
        self.port = parsed.port or (443 if self.use_ssl else 80)
        self.path = parsed.path if parsed.path else "/"
        if parsed.query:
            self.path += "?" + parsed.query
            
        self.room = room
        self.username = username
        self.sock = None
        self.running = False
        self.send_lock = threading.Lock()

    def _recv_exact(self, num_bytes):
        if num_bytes == 0:
            return b""
        buf = bytearray()
        consecutive_errors = 0
        
        while len(buf) < num_bytes:
            if not self.running:
                return None
            try:
                chunk = self.sock.recv(num_bytes - len(buf))
                if not chunk:
                    return None
                buf.extend(chunk)
                consecutive_errors = 0
            except (socket.timeout, TimeoutError):
                continue
            except ssl.SSLError as e:
                err_str = str(e).lower()
                if "timed out" in err_str or "want read" in err_str or "eagain" in err_str:
                    continue
                return None
            except BlockingIOError:
                time.sleep(0.01)
                continue
            except Exception:
                consecutive_errors += 1
                if consecutive_errors > 5:
                    return None
                time.sleep(0.1)
        return bytes(buf)

    def connect(self):
        STATE.log(f"Connecting: {self.host}:{self.port}")
        try:
            raw_sock = socket.create_connection((self.host, self.port), timeout=30.0)
            if self.use_ssl:
                context = ssl.create_default_context()
                self.sock = context.wrap_socket(raw_sock, server_hostname=self.host)
            else:
                self.sock = raw_sock

            key = base64.b64encode(os.urandom(16)).decode()
            host_header = self.host if self.port in (80, 443) else f"{self.host}:{self.port}"
            
            handshake = (
                f"GET {self.path} HTTP/1.1\r\nHost: {host_header}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                f"Origin: https://{self.host}\r\nUser-Agent: EasyBlendClient/9.6.0\r\n\r\n"
            )
            self.sock.sendall(handshake.encode('utf-8'))
            
            header_accumulator = b""
            while b"\r\n\r\n" not in header_accumulator:
                single_byte = self.sock.recv(1)
                if not single_byte:
                    raise ConnectionError("Handshake dropped.")
                header_accumulator += single_byte
                
            if "101 Switching Protocols" not in header_accumulator.decode('utf-8', errors='ignore'):
                raise ConnectionError("Handshake Refused.")
            
            self.running = True
            self.sock.settimeout(15.0) 
            
            threading.Thread(target=self._listen_loop, daemon=True).start()
            threading.Thread(target=self._send_loop, daemon=True).start()
            threading.Thread(target=self._heartbeat_loop, daemon=True).start()
            
            STATE.out_queue.put({"type": "join", "room": self.room, "sender": self.username})
        except Exception as e:
            self.running = False
            STATE.disconnect_reason = f"Network Fault: {str(e)}"
            raise e

    def _heartbeat_loop(self):
        while self.running:
            time.sleep(5)
            if not self.running:
                break
            try:
                with self.send_lock:
                    self.sock.sendall(bytearray([0x89, 0x80] + list(os.urandom(4))))
            except Exception:
                pass
            
            try:
                STATE.out_queue.put({
                    "type": "presence", "room": STATE.room_id, 
                    "sender": STATE.local_username, "is_host": STATE.is_host
                })
            except Exception:
                pass

    def _send_loop(self):
        while self.running:
            try:
                msg = STATE.out_queue.get(timeout=0.2)
                payload = json.dumps(msg).encode('utf-8')
                length = len(payload)
                
                with self.send_lock:
                    header = bytearray([0x81])
                    if length <= 125:
                        header.append(length | 0x80)
                    elif length <= 65535:
                        header.append(126 | 0x80)
                        header.extend(struct.pack("!H", length))
                    else:
                        header.append(127 | 0x80)
                        header.extend(struct.pack("!Q", length))
                        
                    mask = os.urandom(4)
                    header.extend(mask)
                    masked = bytearray(b ^ mask[i % 4] for i, b in enumerate(payload))
                    self.sock.sendall(header + masked)
            except queue.Empty:
                continue
            except Exception as e:
                terminal_log("NETWORK", f"Transmission Fault: {e}")
                self.disconnect(reason="Transmission Fault")
                break

    def _listen_loop(self):
        message_buffer = bytearray()
        while self.running:
            try:
                head = self._recv_exact(2)
                if not head:
                    break
                
                fin = bool(head[0] & 0x80)
                opcode = head[0] & 0x0F
                length = head[1] & 0x7F
                
                if length == 126:
                    length = struct.unpack("!H", self._recv_exact(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self._recv_exact(8))[0]
                
                payload = self._recv_exact(length)
                if payload is None:
                    break
                
                if opcode == 0x8:
                    break 
                elif opcode == 0x9:
                    with self.send_lock:
                        header = bytearray([0x8A])
                        if len(payload) <= 125:
                            header.append(len(payload) | 0x80)
                            mask = os.urandom(4)
                            header.extend(mask)
                            self.sock.sendall(header + bytearray(b ^ mask[i % 4] for i, b in enumerate(payload)))
                        else:
                            self.sock.sendall(bytearray([0x8A, 0x80]) + os.urandom(4))
                elif opcode == 0xA:
                    continue
                elif opcode in (0x1, 0x2, 0x0): 
                    message_buffer.extend(payload)
                    if fin:
                        if message_buffer:
                            try:
                                STATE.in_queue.put(json.loads(message_buffer.decode('utf-8')))
                            except Exception:
                                pass
                        message_buffer.clear()
            except Exception as e: 
                terminal_log("NETWORK", f"Listen Drop: {e}")
                break
                
        self.disconnect(reason="Socket Closed by Remote.")

    def disconnect(self, reason="Manual Disconnect"):
        if not self.running:
            return
        self.running = False
        STATE.log(f"Link Dropped: {reason}")
        try:
            if self.sock:
                self.sock.sendall(bytearray([0x88, 0x80]) + os.urandom(4))
                self.sock.close()
        except Exception:
            pass

# =================================================================
# 3. UNIVERSAL DEPSGRAPH DETECTOR
# =================================================================
@bpy.app.handlers.persistent
def on_depsgraph_update(scene, depsgraph):
    if not STATE.ws or not STATE.ws.running:
        return
    if STATE.is_syncing:
        return

    ensure_uids()
    current_time = time.time()
    
    for update in depsgraph.updates:
        updated_id = getattr(update, "id", None)
        if not updated_id:
            continue
        uid = None
        
        try:
            if isinstance(updated_id, bpy.types.Object):
                uid = updated_id.get("eb_uid")
            elif isinstance(updated_id, bpy.types.Action):
                for obj in scene.objects:
                    if obj.animation_data and obj.animation_data.action == updated_id:
                        uid = obj.get("eb_uid")
                        break
            elif isinstance(updated_id, bpy.types.Mesh):
                for obj in scene.objects:
                    if obj.data == updated_id:
                        uid = obj.get("eb_uid")
                        break
            elif isinstance(updated_id, bpy.types.Material):
                for obj in scene.objects:
                    if obj.type == 'MESH' and obj.data and updated_id in list(obj.data.materials):
                        uid = obj.get("eb_uid")
                        break
            elif isinstance(updated_id, (bpy.types.Armature, bpy.types.Curve, bpy.types.Light, bpy.types.Camera)):
                for obj in scene.objects:
                    if obj.data == updated_id:
                        uid = obj.get("eb_uid")
                        break
        except (ReferenceError, RuntimeError):
            continue

        if uid:
            if current_time - STATE.network_update_immunity.get(uid, 0) < 1.5:
                continue
            STATE.object_outbox[uid] = current_time
            STATE.spawn_immunity[uid] = current_time 

# =================================================================
# 4. EXPORTER & STREAMER (OUTGOING SYNC QUEUE)
# =================================================================
def process_object_outbox():
    if not STATE.ws or not STATE.ws.running or STATE.is_syncing: 
        return 0.1

    if not STATE.object_outbox:
        return 0.1

    current_time = time.time()
    uids_to_send = []
    
    for uid, last_mod in list(STATE.object_outbox.items()):
        if current_time - last_mod > 0.15: 
            uids_to_send.append(uid)

    for uid in uids_to_send:
        if uid in STATE.object_outbox:
            del STATE.object_outbox[uid]

    if not uids_to_send:
        return 0.1

    objs_to_export = set()
    cols_to_export = set()

    for uid in uids_to_send:
        obj = STATE.uid_cache.get(uid)
        if not obj:
            for scene_obj in bpy.context.scene.objects:
                try:
                    if scene_obj.get("eb_uid") == uid:
                        obj = scene_obj
                        STATE.uid_cache[uid] = scene_obj
                        break
                except (ReferenceError, RuntimeError):
                    pass
        try:
            if obj and obj.name in bpy.data.objects:
                STATE.spawn_immunity[uid] = time.time()
                
                # Fetch full contiguous hierarchy to prevent mesh fracturing
                hierarchy = get_full_hierarchy(obj)
                
                for h_obj in hierarchy:
                    h_obj["eb_change_id"] = str(uuid.uuid4())
                    objs_to_export.add(h_obj)
                    
                    for col in bpy.data.collections:
                        if h_obj.name in col.objects:
                            cols_to_export.add(col)
        except (ReferenceError, RuntimeError):
            pass

    if not objs_to_export:
        return 0.1
    
    stamp_collection_maps(objs_to_export)

    terminal_log("DELTA EXPORT", f"Packaging {len(objs_to_export)} object(s).")
    filepath = get_temp_file("_delta_obj.blend")
    try:
        ensure_uids()
        STATE.is_uploading = True 
        trigger_ui_update()
        
        export_payload = objs_to_export | cols_to_export
        bpy.data.libraries.write(filepath, export_payload, fake_user=True)
        
        def delta_upload_worker(path, room_id, username):
            try:
                with open(path, "rb") as f:
                    raw_data = f.read()
                file_hash = hashlib.sha256(raw_data).hexdigest()
                compressed_data = zlib.compress(raw_data, level=6) 
                
                chunk_size = 1024 * 64
                chunks = [compressed_data[i:i+chunk_size] for i in range(0, len(compressed_data), chunk_size)]
                
                STATE.out_queue.put({
                    "type": "object_delta_start", "room": room_id, 
                    "chunks": len(chunks), "hash": file_hash, "sender": username
                })
                
                for i, c in enumerate(chunks):
                    STATE.out_queue.put({
                        "type": "object_delta_chunk", "room": room_id, "index": i, 
                        "data": base64.b64encode(c).decode('utf-8'), "sender": username
                    })
                    time.sleep(0.001) 
                    
                STATE.out_queue.put({"type": "object_delta_end", "room": room_id, "sender": username})
            except Exception as e:
                terminal_log("DELTA_EXPORT_ERR", "Upload Thread Failed", str(e))
            finally:
                STATE.is_uploading = False
                if os.path.exists(path): 
                    try: os.remove(path)
                    except Exception: pass
                    
        threading.Thread(target=delta_upload_worker, args=(filepath, STATE.room_id, STATE.local_username), daemon=True).start()
    except Exception as e:
        STATE.is_uploading = False
        terminal_log("EXPORT ERROR", f"Object delta export failed: {e}")
        trigger_ui_update()
        
    return 0.1

def broadcast_host_manifest():
    if not STATE.ws or not STATE.ws.running or not STATE.is_host or STATE.is_syncing:
        return 2.0 
        
    ensure_uids()
    active_uids = []
    active_col_uids = []
    
    for obj in bpy.data.objects:
        try:
            if obj.name and obj.get("eb_uid"):
                active_uids.append(obj.get("eb_uid"))
        except (ReferenceError, RuntimeError):
            pass
        
    for col in bpy.data.collections:
        try:
            if col.name and col.get("eb_uid"):
                active_col_uids.append(col.get("eb_uid"))
        except (ReferenceError, RuntimeError):
            pass
    
    STATE.out_queue.put({
        "type": "sync_manifest",
        "sender": STATE.local_username,
        "room": STATE.room_id,
        "active_uids": active_uids,
        "active_col_uids": active_col_uids
    })
    return 2.0

def scan_local_deletions():
    if not STATE.ws or not STATE.ws.running or STATE.is_syncing: 
        return 1.0
    
    missing_uids = []
    for uid, obj in list(STATE.uid_cache.items()):
        try:
            _ = obj.name
            if obj.name not in bpy.data.objects or obj.users == 0: 
                missing_uids.append(uid)
        except (ReferenceError, RuntimeError): 
            missing_uids.append(uid)
    
    for uid in missing_uids:
        STATE.out_queue.put({
            "type": "event_delete", "sender": STATE.local_username,
            "room": STATE.room_id, "uid": uid
        })
        if uid in STATE.uid_cache:
            del STATE.uid_cache[uid]
        
    return 1.0

def process_action_queue():
    while not STATE.action_queue.empty():
        try:
            action = STATE.action_queue.get_nowait()
            atype = action.get("type")
            
            if atype == "EVENT_DELETE":
                uid = action.get("uid")
                obj = STATE.uid_cache.get(uid)
                if not obj:
                    for o in bpy.data.objects:
                        try:
                            if o.get("eb_uid") == uid:
                                obj = o
                                break
                        except (ReferenceError, RuntimeError):
                            pass
                if obj:
                    try:
                        STATE.is_applying_sync = True
                        force_object_mode()
                        clean_object_data(obj)
                    except Exception:
                        pass
                    finally:
                        STATE.is_applying_sync = False
                if uid in STATE.uid_cache:
                    del STATE.uid_cache[uid]
        except queue.Empty:
            break
    return 0.05

# =================================================================
# 5. INCOMING PAYLOAD ASSEMBLY & DEDUPLICATION ENGINE
# =================================================================
def apply_incoming_delta_payload(filepath, sender, is_hard_sync=False):
    """ Purges outdated object clones and replaces them cleanly with the new ones. """
    STATE.is_applying_sync = True
    trigger_ui_update()
    try:
        force_object_mode()
        
        if is_hard_sync:
            # Wipe locally existing networked items to perfectly align with hard sync data
            for obj in list(bpy.data.objects):
                if obj.get("eb_uid"):
                    clean_object_data(obj)
            for col in list(bpy.data.collections):
                if col.get("eb_uid"):
                    try: bpy.data.collections.remove(col, do_unlink=True)
                    except Exception: pass
            STATE.uid_cache.clear()
            
        existing_objects = list(bpy.data.objects)
        existing_collections = list(bpy.data.collections)
        
        with bpy.data.libraries.load(filepath, link=False) as (data_from, data_to):
            data_to.objects = data_from.objects
            data_to.collections = data_from.collections

        # Process Collections safely without duplicate overlaps or purging contents
        if not is_hard_sync:
            for new_col in data_to.collections:
                if new_col is None:
                    continue
                uid = new_col.get("eb_uid")
                if not uid:
                    continue
                
                for old_col in existing_collections:
                    if old_col.name in bpy.data.collections and old_col.get("eb_uid") == uid:
                        # 1. Remap parents
                        for p_col in existing_collections:
                            if old_col.name in p_col.children and p_col.name != new_col.name:
                                if new_col.name not in p_col.children:
                                    try: p_col.children.link(new_col)
                                    except Exception: pass
                        if old_col.name in bpy.context.scene.collection.children:
                            if new_col.name not in bpy.context.scene.collection.children:
                                try: bpy.context.scene.collection.children.link(new_col)
                                except Exception: pass
                        
                        # 2. Preserve non-updated objects
                        for o in list(old_col.objects):
                            if o.name not in new_col.objects:
                                try: new_col.objects.link(o)
                                except Exception: pass
                                
                        # 3. Preserve non-updated child collections
                        for child in list(old_col.children):
                            if child.name not in new_col.children:
                                try: new_col.children.link(child)
                                except Exception: pass
                                
                        # 4. Erase old duplicate col
                        try: bpy.data.collections.remove(old_col, do_unlink=True)
                        except Exception: pass

        for new_obj in data_to.objects:
            if new_obj is None:
                continue
            
            uid = new_obj.get("eb_uid")
            incoming_change_id = new_obj.get("eb_change_id")
            
            if not uid:
                continue

            if not is_hard_sync:
                duplicate_old_objs = []
                skip_spawn = False
                
                for old_obj in existing_objects:
                    try:
                        if old_obj.name in bpy.data.objects and old_obj.get("eb_uid") == uid:
                            if old_obj.get("eb_change_id") == incoming_change_id:
                                skip_spawn = True
                            duplicate_old_objs.append(old_obj)
                    except (ReferenceError, RuntimeError):
                        pass
                
                if skip_spawn:
                    clean_object_data(new_obj)
                    continue

                # Fully purge outdated versions
                for old_obj in duplicate_old_objs:
                    clean_object_data(old_obj)
            
            STATE.uid_cache[uid] = new_obj
            STATE.spawn_immunity[uid] = time.time()
            STATE.network_update_immunity[uid] = time.time()
                    
        relink_hierarchy_and_parents(data_to.objects, data_to.collections)
        
        if bpy.context.view_layer:
            bpy.context.view_layer.update() 
    except Exception as e:
        terminal_log("DEDUPLICATION FATAL", str(e))
    finally:
        STATE.is_applying_sync = False
        if os.path.exists(filepath):
            try: os.remove(filepath)
            except Exception: pass
        trigger_ui_update()

def process_fifo_task_queue():
    if STATE.sync_task_queue.empty():
        return 0.033

    try:
        task = STATE.sync_task_queue.get_nowait()
        task_type = task.get("type")
        
        if task_type == "APPLY_DELTA":
            apply_incoming_delta_payload(task["filepath"], task["sender"], is_hard_sync=False)
        elif task_type == "APPLY_HARD_SYNC":
            apply_incoming_delta_payload(task["filepath"], task["sender"], is_hard_sync=True)
    except queue.Empty:
        pass
    except Exception as e:
        terminal_log("FIFO QUEUE ERROR", str(e))

    return 0.033

def apply_incoming_data():
    props = bpy.context.scene.easyblend_props
    processed = False
    start_time = time.time()

    if props.connected and (not STATE.ws or not STATE.ws.running):
        props.connected = False
        props.status = f"Disconnected: {STATE.disconnect_reason}"
        props.sync_progress = 0.0
        STATE.active_users.clear()
        STATE.is_downloading = STATE.is_uploading = False
        trigger_ui_update()
        return 0.1

    if not STATE.ws or not STATE.ws.running:
        return 0.1
        
    # GC: Clear dropped/stale network chunk queues to stop the UI from hanging permanently.
    stale_senders = []
    for s, buf in STATE.incoming_object_buffers.items():
        if start_time - buf.get("timestamp", start_time) > 20.0:
            stale_senders.append(s)
    for s in stale_senders:
        del STATE.incoming_object_buffers[s]
        STATE.log("Cleared dropped chunk buffer.")
        processed = True

    while not STATE.in_queue.empty():
        try:
            msg = STATE.in_queue.get_nowait()
            mtype = msg.get("type")
            sender = msg.get("sender", "Unknown")

            if mtype == "system":
                STATE.log(f"SERVER: {msg.get('message', '')}")
                if "Successfully authenticated" in msg.get('message', ''):
                    props.status = "Hosting Active." if STATE.is_host else "Connected & Synced."
                processed = True
                continue
            elif mtype == "error":
                STATE.log(f"REJECTED: {msg.get('message', '')}")
                if props.connected:
                    bpy.ops.easyblend.disconnect()
                processed = True
                continue

            if sender == STATE.local_username:
                continue 

            if mtype in ("join", "presence"):
                STATE.active_users[sender] = {"is_host": msg.get("is_host", False), "last_seen": time.time()}
                processed = True

            elif mtype == "sync_manifest":
                if not STATE.is_host and not STATE.is_syncing:
                    host_uids = set(msg.get("active_uids", []))
                    host_col_uids = set(msg.get("active_col_uids", []))
                    local_objects = list(bpy.data.objects) 
                    purge_count = 0
                    
                    for local_obj in local_objects:
                        try:
                            uid = local_obj.get("eb_uid")
                            if uid and uid not in host_uids:
                                immunity_time = STATE.spawn_immunity.get(uid, 0.0)
                                if time.time() - immunity_time < 15.0:
                                    continue
                                force_object_mode()
                                clean_object_data(local_obj)
                                purge_count += 1
                        except (ReferenceError, RuntimeError):
                            pass
                            
                    for local_col in list(bpy.data.collections):
                        try:
                            uid = local_col.get("eb_uid")
                            if uid and uid not in host_col_uids:
                                bpy.data.collections.remove(local_col, do_unlink=True)
                                purge_count += 1
                        except (ReferenceError, RuntimeError):
                            pass
                    
                    if purge_count > 0:
                        STATE.log(f"Purged {purge_count} ghost object/collection(s).")
                    processed = True

            elif mtype == "event_delete":
                STATE.action_queue.put({"type": "EVENT_DELETE", "uid": msg.get("uid")})
                processed = True

            elif mtype == "object_delta_start":
                STATE.incoming_object_buffers[sender] = {
                    "chunks": msg.get("chunks", 1), "hash": msg.get("hash", ""),
                    "buffer": {}, "received": 0, "timestamp": time.time()
                }
            
            elif mtype == "object_delta_chunk":
                if sender in STATE.incoming_object_buffers:
                    buf = STATE.incoming_object_buffers[sender]
                    buf["buffer"][msg.get("index")] = base64.b64decode(msg.get("data"))
                    buf["received"] += 1
                    buf["timestamp"] = time.time()
                    
            elif mtype == "object_delta_end":
                if sender in STATE.incoming_object_buffers:
                    buf = STATE.incoming_object_buffers[sender]
                    filepath = get_temp_file(f"_delta_recv_{sender}.blend")
                    
                    try:
                        if len(buf["buffer"]) != buf["chunks"]:
                            raise Exception("Missing chunks, dropped.")
                            
                        compressed_data = bytearray()
                        for i in range(buf["chunks"]):
                            compressed_data.extend(buf["buffer"][i])
                        decompressed_data = zlib.decompress(compressed_data)
                        
                        with open(filepath, "wb") as f:
                            f.write(decompressed_data)
                        
                        if hashlib.sha256(decompressed_data).hexdigest() == buf["hash"]:
                            STATE.sync_task_queue.put({"type": "APPLY_DELTA", "filepath": filepath, "sender": sender})
                    except Exception as e:
                        terminal_log("DELTA FATAL", str(e))
                        if os.path.exists(filepath):
                            try: os.remove(filepath)
                            except Exception: pass
                    finally:
                        del STATE.incoming_object_buffers[sender]
                    processed = True

            elif mtype == "hard_sync_start":
                STATE.log("Downloading scene context...")
                STATE.is_downloading = True
                STATE.total_chunks = msg.get("chunks", 1)
                STATE.expected_hash = msg.get("hash", "")
                STATE.received_chunks = 0
                STATE.file_buffer = {}
                props.sync_progress = 0.0
                processed = True
                
            elif mtype == "hard_sync_chunk":
                STATE.file_buffer[msg.get("index")] = base64.b64decode(msg.get("data"))
                STATE.received_chunks += 1
                props.sync_progress = (STATE.received_chunks / STATE.total_chunks) * 100.0
                processed = True
                
            elif mtype == "hard_sync_end":
                STATE.log("Decompressing master scene context...")
                filepath = get_temp_file(".blend")
                try:
                    compressed_data = bytearray()
                    for i in range(STATE.total_chunks):
                        if i in STATE.file_buffer:
                            compressed_data.extend(STATE.file_buffer[i])
                    
                    decompressed_data = zlib.decompress(compressed_data)
                    with open(filepath, "wb") as f:
                        f.write(decompressed_data)
                    
                    if hashlib.sha256(decompressed_data).hexdigest() == STATE.expected_hash:
                        STATE.sync_task_queue.put({"type": "APPLY_HARD_SYNC", "filepath": filepath, "sender": sender})
                        STATE.log("Master scene sync queued.")
                        props.status = "Connected & Synced."
                    else:
                        props.status = "Data Corrupt Error"
                except Exception as append_err:
                    props.status = f"Append Exception: {append_err}"
                finally:
                    STATE.is_downloading = False
                processed = True

            elif mtype == "request_hard_sync":
                if not STATE.is_host or STATE.is_syncing:
                    continue
                
                STATE.log(f"Sync requested by {sender}. Exporting...")
                ensure_uids() 
                STATE.is_uploading = True
                trigger_ui_update()
                
                try:
                    filepath = get_temp_file(".blend")
                    stamp_collection_maps(list(bpy.data.objects))
                    export_payload = set(bpy.data.objects) | set(bpy.data.collections)
                    bpy.data.libraries.write(filepath, export_payload, fake_user=True)
                    
                    def upload_worker(path, target, room_id, username):
                        try:
                            with open(path, "rb") as f:
                                raw_data = f.read()
                            file_hash = hashlib.sha256(raw_data).hexdigest()
                            compressed_data = zlib.compress(raw_data, level=6) 
                            chunk_size = 1024 * 64 
                            chunks = [compressed_data[i:i+chunk_size] for i in range(0, len(compressed_data), chunk_size)]
                            
                            STATE.out_queue.put({"type": "hard_sync_start", "room": room_id, "chunks": len(chunks), "hash": file_hash, "sender": username})
                            for i, c in enumerate(chunks):
                                STATE.out_queue.put({
                                    "type": "hard_sync_chunk", "room": room_id, "index": i, 
                                    "data": base64.b64encode(c).decode('utf-8'), "sender": username
                                })
                                time.sleep(0.001) 
                            STATE.out_queue.put({"type": "hard_sync_end", "room": room_id, "sender": username})
                        except Exception:
                            pass
                        finally:
                            STATE.is_uploading = False
                            if os.path.exists(path): 
                                try: os.remove(path)
                                except Exception: pass
                        
                    threading.Thread(target=upload_worker, args=(filepath, sender, STATE.room_id, STATE.local_username), daemon=True).start()
                except Exception as e:
                    STATE.is_uploading = False
                    props.status = "Export Error"
                    trigger_ui_update()
        
        except queue.Empty:
            break
        except Exception:
            pass

        if time.time() - start_time > 0.04:
            break 

    current_time = time.time()
    old_peer_count = len(STATE.active_users)
    STATE.active_users = {k: v for k, v in STATE.active_users.items() if current_time - v["last_seen"] < 35.0}
    
    if len(STATE.active_users) != old_peer_count:
        processed = True
    if processed:
        trigger_ui_update()
        
    return 0.033

# =================================================================
# 6. USER INTERFACE & RED SYNC BAR
# =================================================================
class EasyBlendProps(bpy.types.PropertyGroup):
    url: bpy.props.StringProperty(name="Server URL", default="wss://server-blendcollab.onrender.com")
    room: bpy.props.StringProperty(name="Room ID", default="CollabRoom")
    status: bpy.props.StringProperty(default="Disconnected")
    connected: bpy.props.BoolProperty(default=False)
    sync_progress: bpy.props.FloatProperty(name="Transfer", subtype='PERCENTAGE', min=0.0, max=100.0, default=0.0)

class EASYBLEND_OT_host(bpy.types.Operator):
    bl_idname = "easyblend.host"
    bl_label = "Host Workspace"
    
    def execute(self, context):
        props = context.scene.easyblend_props
        STATE.is_host = True
        STATE.room_id = props.room
        props.status = "Connecting..."
        trigger_ui_update()
        
        try:
            STATE.ws = WebSocketCore(props.url, STATE.room_id, STATE.local_username)
            STATE.ws.connect()
            STATE.out_queue.put({"type": "presence", "room": STATE.room_id, "sender": STATE.local_username, "is_host": True})
            props.connected = True
            ensure_uids()
            
            if not bpy.app.timers.is_registered(apply_incoming_data):
                bpy.app.timers.register(apply_incoming_data)
            if not bpy.app.timers.is_registered(process_fifo_task_queue):
                bpy.app.timers.register(process_fifo_task_queue)
            if not bpy.app.timers.is_registered(process_object_outbox):
                bpy.app.timers.register(process_object_outbox)
            if not bpy.app.timers.is_registered(scan_local_deletions):
                bpy.app.timers.register(scan_local_deletions)
            if not bpy.app.timers.is_registered(process_action_queue):
                bpy.app.timers.register(process_action_queue)
            if not bpy.app.timers.is_registered(broadcast_host_manifest):
                bpy.app.timers.register(broadcast_host_manifest)
        except Exception:
            props.status = "Connection Failed"
            props.connected = False
        return {'FINISHED'}

class EASYBLEND_OT_join(bpy.types.Operator):
    bl_idname = "easyblend.join"
    bl_label = "Join Room"
    
    def execute(self, context):
        props = context.scene.easyblend_props
        STATE.is_host = False
        STATE.room_id = props.room
        props.status = "Connecting..."
        trigger_ui_update()
        
        try:
            STATE.ws = WebSocketCore(props.url, STATE.room_id, STATE.local_username)
            STATE.ws.connect()
            STATE.out_queue.put({"type": "presence", "room": STATE.room_id, "sender": STATE.local_username, "is_host": False})
            props.connected = True
            
            def delayed_request():
                if STATE.ws and STATE.ws.running:
                    STATE.out_queue.put({"type": "request_hard_sync", "room": STATE.room_id, "sender": STATE.local_username})
            threading.Timer(1.0, delayed_request).start()
            
            if not bpy.app.timers.is_registered(apply_incoming_data):
                bpy.app.timers.register(apply_incoming_data)
            if not bpy.app.timers.is_registered(process_fifo_task_queue):
                bpy.app.timers.register(process_fifo_task_queue)
            if not bpy.app.timers.is_registered(process_object_outbox):
                bpy.app.timers.register(process_object_outbox)
            if not bpy.app.timers.is_registered(scan_local_deletions):
                bpy.app.timers.register(scan_local_deletions)
            if not bpy.app.timers.is_registered(process_action_queue):
                bpy.app.timers.register(process_action_queue)
        except Exception:
            props.status = "Connection Failed"
            props.connected = False
        return {'FINISHED'}

class EASYBLEND_OT_disconnect(bpy.types.Operator):
    bl_idname = "easyblend.disconnect"
    bl_label = "Disconnect"
    
    def execute(self, context):
        if STATE.ws:
            STATE.ws.disconnect(reason="User disconnected.")
        props = context.scene.easyblend_props
        props.connected = False
        props.status = "Disconnected"
        props.sync_progress = 0.0
        STATE.active_users.clear()
        STATE.is_downloading = STATE.is_uploading = False
        trigger_ui_update()
        return {'FINISHED'}

class EASYBLEND_PT_main(bpy.types.Panel):
    bl_label = "EasyBlend Network Hub"
    bl_idname = "EASYBLEND_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'EasyBlend'

    def draw(self, context):
        layout = self.layout
        props = context.scene.easyblend_props
        
        if STATE.is_syncing:
            red_box = layout.box()
            red_box.alert = True 
            col = red_box.column(align=True)
            col.scale_y = 1.3
            col.label(text="SYNCING, PLEASE WAIT", icon='ERROR')
            if STATE.is_downloading or STATE.is_uploading:
                col.prop(props, "sync_progress", text="Transfer Progress")
            layout.separator()

        box = layout.box()
        if not props.connected:
            box.label(text="Network Settings", icon='WORLD')
            box.prop(props, "url")
            box.prop(props, "room")
            layout.separator()
            col = layout.column(align=True)
            col.scale_y = 1.3 
            col.operator("easyblend.host", text="Host Workspace", icon='OUTLINER_OB_ARMATURE')
            col.operator("easyblend.join", text="Join & Sync Workspace", icon='USER')
        else:
            header_row = box.row()
            header_row.label(text="NETWORK ACTIVE", icon='URL')
            header_row.operator("easyblend.disconnect", text="Disconnect", icon='CANCEL')
            
            info_col = box.column(align=True)
            info_col.label(text=f"Room: {props.room}", icon='GROUP')
            
            if STATE.incoming_object_buffers or STATE.object_outbox:
                info_col.label(text="Processing Delta Queue...", icon='MODIFIER')
            
        layout.separator()
        action_box = layout.box()
        action_box.label(text=f"Status: {props.status}", icon='INFO')
        
        log_box = action_box.box()
        log_box.label(text="System Event Monitor", icon='CONSOLE')
        col = log_box.column(align=True)
        for log_msg in STATE.ui_logs:
            col.label(text=log_msg)

class EASYBLEND_PT_Peers(bpy.types.Panel):
    bl_label = "Network Peers"
    bl_idname = "EASYBLEND_PT_peers"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'EasyBlend'

    def draw(self, context):
        layout = self.layout
        props = context.scene.easyblend_props
        
        if not props.connected:
            layout.label(text="Join a room to see peers.", icon='INFO')
            return
            
        layout.label(text=f"Active Peers ({len(STATE.active_users) + 1})", icon='COMMUNITY')
        
        box = layout.box()
        row = box.row()
        row.label(text=f"{STATE.local_username} (You)", icon='USER_P')
        row.label(text="[HOST]" if STATE.is_host else "[CLIENT]")
        
        for username, info in sorted(STATE.active_users.items()):
            row = box.row()
            row.label(text=username, icon='USER')
            row.label(text="[HOST]" if info.get("is_host") else "[CLIENT]")

# =================================================================
# 7. REGISTRATION MANAGEMENT
# =================================================================
classes = (
    EasyBlendProps,
    EASYBLEND_OT_host,
    EASYBLEND_OT_join,
    EASYBLEND_OT_disconnect,
    EASYBLEND_PT_main,
    EASYBLEND_PT_Peers,
)

def register():
    for cls in classes:
        if hasattr(bpy.types, cls.__name__):
            try:
                bpy.utils.unregister_class(cls)
            except Exception:
                pass
        bpy.utils.register_class(cls)
        
    bpy.types.Scene.easyblend_props = bpy.props.PointerProperty(type=EasyBlendProps)
    if on_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(on_depsgraph_update)

def unregister():
    if STATE.ws:
        STATE.ws.disconnect(reason="Addon unregistered.")
    
    if bpy.app.timers.is_registered(apply_incoming_data):
        bpy.app.timers.unregister(apply_incoming_data)
    if bpy.app.timers.is_registered(process_fifo_task_queue):
        bpy.app.timers.unregister(process_fifo_task_queue)
    if bpy.app.timers.is_registered(process_object_outbox):
        bpy.app.timers.unregister(process_object_outbox)
    if bpy.app.timers.is_registered(scan_local_deletions):
        bpy.app.timers.unregister(scan_local_deletions)
    if bpy.app.timers.is_registered(process_action_queue):
        bpy.app.timers.unregister(process_action_queue)
    if bpy.app.timers.is_registered(broadcast_host_manifest):
        bpy.app.timers.unregister(broadcast_host_manifest)
    
    if on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(on_depsgraph_update)

    for cls in reversed(classes): 
        if hasattr(bpy.types, cls.__name__):
            try:
                bpy.utils.unregister_class(cls)
            except Exception:
                pass

    if hasattr(bpy.types.Scene, "easyblend_props"):
        del bpy.types.Scene.easyblend_props

if __name__ == "__main__":
    register()
