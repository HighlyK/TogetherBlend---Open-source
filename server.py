import asyncio
import json
import logging
import os
import http
import websockets
import datetime

# ============================================================================
# ⚙️ SERVER CONFIGURATION & PRODUCTION LOGGING
# ============================================================================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - [%(process)d] [%(module)s] %(message)s'
)

# Global state to track active collaboration channels and their connected clients
# Structure: { "room_id": set(client_websocket_1, client_websocket_2, ...) }
ROOMS = {}

# Performance metrics tracking
METRICS = {
    "total_connections_served": 0,
    "total_payload_bytes_routed": 0
}

# ============================================================================
# 🩺 RENDER NATIVE HEALTH CHECK INTERCEPTOR
# ============================================================================
async def process_request(path, headers):
    """
    Intersects all incoming HTTP requests before the WebSocket handshake triggers.
    Render requires applications to respond with an HTTP 200 OK to standard web probes.
    If the 'Upgrade' header is missing, this treats it as a health check and keeps
    the Render service marked as 'Healthy' and online.
    """
    if "Upgrade" not in headers:
        # Structured log for Render system monitor queries
        logging.info(f"Received HTTP request on '{path}' - Serving Render Health Check.")
        return (
            http.HTTPStatus.OK, 
            [
                ("Content-Type", "text/plain"),
                ("Server", "EasyBlend-HighThroughput-Router")
            ], 
            b"EasyBlend Protocol Production Router Active\n"
        )
    # Return None to pass the request forward to the standard WebSocket handshake
    return None

# ============================================================================
# 📡 ASYNCHRONOUS HIGH-THROUGHPUT BROADCASTING ENGINE
# ============================================================================
async def send_to_client(client, message, session_id):
    """
    Transmits a message payload asynchronously to an individual socket client.
    Catches disconnected instances instantly to isolate and protect the event loop.
    """
    try:
        await client.send(message)
    except websockets.exceptions.ConnectionClosed:
        if session_id in ROOMS:
            ROOMS[session_id].discard(client)
    except Exception as e:
        logging.error(f"Transmission delivery failure in room '{session_id}': {e}")
        if session_id in ROOMS:
            ROOMS[session_id].discard(client)

async def broadcast(session_id, message, sender_websocket=None):
    """
    Distributes message payloads concurrently across all room participants.
    Utilizes raw task gathering so that clients with poor network speeds do not 
    bottleneck performance for the rest of the room.
    """
    if session_id not in ROOMS:
        return

    # Snapshot client references to eliminate runtime mutation errors during execution
    active_clients = list(ROOMS[session_id])
    
    # Measure network throughput volume
    METRICS["total_payload_bytes_routed"] += len(message)
    
    # Construct concurrent delivery items bypassing the original sender
    tasks = [
        asyncio.create_task(send_to_client(client, message, session_id))
        for client in active_clients
        if client != sender_websocket
    ]
    
    if tasks:
        await asyncio.gather(*tasks)

# ============================================================================
# 🔗 CONNECTION LIFECYCLE HANDLER
# ============================================================================
async def handler(websocket):
    """
    Manages client connectivity lifecycles from initialization through closure.
    Handles authentication parsing, routing, and memory optimization steps.
    """
    session_id = None
    username = "Unknown"
    METRICS["total_connections_served"] += 1
    
    try:
        # 1. Await initial registration transmission framework
        initial_message = await websocket.recv()
        
        try:
            data = json.loads(initial_message)
        except json.JSONDecodeError:
            await websocket.send(json.dumps({
                "type": "error", 
                "message": "Fatal: Invalid JSON structure submitted during handshake initialization."
            }))
            return

        # 2. Universal Room Distribution Setup
        if data.get("type") == "join":
            session_id = data.get("room") or data.get("session_id")
            username = data.get("sender") or data.get("username") or "Anonymous"
            
            if not session_id:
                await websocket.send(json.dumps({
                    "type": "error", 
                    "message": "Fatal authentication parameters: Missing targeted Room ID."
                }))
                return

            # Register connection descriptor to memory pools securely
            if session_id not in ROOMS:
                ROOMS[session_id] = set()
            ROOMS[session_id].add(websocket)
            
            logging.info(
                f"[{session_id}] Active Event: '{username}' connected. "
                f"Channel Population: {len(ROOMS[session_id])} | "
                f"Historical Total Served: {METRICS['total_connections_served']}"
            )
            
            # Formally acknowledge user connection registration
            await websocket.send(json.dumps({
                "type": "system", 
                "message": f"Successfully authenticated and attached to channel room: {session_id}"
            }))

            # 3. High-Performance Text Routing Loop
            # Highly Optimized: Iterating straight over the socket routes incoming messages 
            # text-strings as-is without overhead processing. This minimizes CPU utilization 
            # and RAM spikes during heavy mesh array or compressed asset swapping updates.
            async for message in websocket:
                await broadcast(session_id, message, sender_websocket=websocket)
                
        else:
            await websocket.send(json.dumps({
                "type": "error", 
                "message": "Fatal protocol workflow: Initial payload format must call 'join'."
            }))
            return
            
    except websockets.exceptions.ConnectionClosedError as e:
        logging.warning(f"[{session_id}] Connection lost abruptly for client '{username}': {e}")
    except websockets.exceptions.ConnectionClosedOK:
        logging.info(f"[{session_id}] Client '{username}' terminated connection gracefully.")
    except Exception as e:
        logging.error(f"[{session_id}] Unhandled operational runtime exception tracking '{username}': {e}")
    finally:
        # 4. Zero-Leak Memory Cleanups
        if session_id and session_id in ROOMS:
            ROOMS[session_id].discard(websocket)
            
            # Completely purge the dictionary collection if the room becomes empty
            if not ROOMS[session_id]:
                del ROOMS[session_id]
                logging.info(f"Purged room channel [{session_id}] from heap layout to preserve system RAM.")

# ============================================================================
# 🚀 SERVER INITIALIZATION PIPELINE
# ============================================================================
async def main():
    # Render binds dynamic public routing targets directly to the 'PORT' environment variable
    PORT = int(os.environ.get("PORT", 8080))
    
    # 256MB capacity threshold to facilitate large project loads safely
    MAX_SIZE = 268435456 
    
    logging.info("======================================================================")
    logging.info(f"🚀 Initializing EasyBlend Cluster Production Server...")
    logging.info(f"🌍 Binding Context: 0.0.0.0:{PORT}")
    logging.info(f"📦 Threshold Limits: Max Payload = 256MB | Keep-Alive Interval = 15s")
    logging.info(f"🛡️ Security Integrations: Render HTTP Probe Passthrough Enabled")
    logging.info("======================================================================")
    
    async with websockets.serve(
        handler, 
        "0.0.0.0", 
        PORT,
        process_request=process_request,   # Intercepts Render health check pings natively
        max_size=MAX_SIZE,                 # Mitigates payload crash vectors on deep updates
        ping_interval=15,                  # Keeps Render Edge load balancers open smoothly
        ping_timeout=20,                   # Network transmission drop tolerance window
        compression="deflate",             # Global network byte reductions
        close_timeout=10                   # Clears connection buffers immediately upon completion
    ):
        await asyncio.Future()             # Loop infinitely

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Server engine shut down manually by administrator command.")
