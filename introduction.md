TogetherBlend: The Real-Time Collaboration Engine for Blender
TogetherBlend fundamentally changes how 3D artists interact within Blender by transforming a traditionally solitary application into a fully synchronized multiplayer workspace. Traditional collaborative workflows in 3D design rely on file sharing or version control systems, which inherently cause bottlenecks because binary .blend files cannot be merged. TogetherBlend bypasses these limitations by utilizing a custom WebSocket infrastructure to stream binary data directly between clients in real-time, allowing multiple users to edit the same scene simultaneously.

What TogetherBlend Can Do
At its core, TogetherBlend is a high-performance synchronization protocol built to handle the complexities of 3D data without interrupting the artist's workflow.

Real-Time Delta Synchronization
Instead of transferring entire project files every time a change is made, TogetherBlend listens for specific modifications within Blender's dependency graph. When an object, mesh, material, or animation is altered, the engine isolates that specific change, compresses it, and streams the binary delta to all other connected peers in a fraction of a second.

Hierarchical Integrity for Complex Animations
One of the most significant challenges in syncing 3D data is maintaining the relationships between connected objects. TogetherBlend features a hierarchical traversal engine designed specifically for complex rigs and parent-child structures. If you animate a multi-part object, the system automatically packages the entire hierarchy tree—from the absolute root down to all leaf children. This ensures that rigs and parented meshes never fracture or leave behind orphaned geometry on other users' screens.

Strict Deduplication and Persistent Identifiers
To prevent chaos when multiple users are spawning or duplicating objects, TogetherBlend assigns persistent, unique identifiers to every data block. If a user duplicates an object using standard Blender shortcuts, the addon automatically intercepts the action, generates fresh identifiers, and registers the new geometry. This strict enforcement prevents ghosting, prevents duplicate items from overlapping, and ensures that when one user deletes an object, it disappears instantly for everyone else in the room.

Automated State Management
The add-on features automated garbage collection and network immunity windows. This means that if a network packet drops or someone briefly loses connection, the system gracefully handles the interruption without corrupting the local file. The engine continuously scans for local deletions and purges outdated object clones, replacing them cleanly with new versions as they arrive via the unified task queue.

How to Use TogetherBlend
Integrating TogetherBlend into your pipeline requires minimal setup, allowing you to focus on design rather than technical configuration.

1. Installation
TogetherBlend installs exactly like any standard Blender add-on. Package the __init__.py script into a zip file named togetherblend.zip. Within Blender, navigate to your preferences, open the add-ons or extensions menu, and install the zip file directly from your disk. Once enabled, the TogetherBlend network hub will appear in the sidebar of your 3D viewport.

2. Connecting to the Server
The system requires a WebSocket server to route the synchronization data. You will need a hosted server address formatted with the secure web socket protocol, such as wss://your-server.onrender.com or whatever custom domain you have deployed the backend to. Enter this server URL and a shared Room ID into the addon's interface.

3. Hosting and Joining
Collaboration requires one user to act as the primary node. The first person to start the session should click "Host Workspace." This establishes their current open Blender scene as the master file and grounds the room.

Subsequent team members will enter the exact same server URL and Room ID, then click "Join Room." Upon joining, TogetherBlend automatically requests a "hard sync." The joining user's scene will be cleared, and the master scene context will be downloaded, decompressed, and applied, perfectly mirroring the host's workspace so everyone begins on the exact same page.

4. The Collaborative Workflow
Once the initial sync is complete, you simply use Blender as you normally would. The add-on runs silently in the background. As you move objects, adjust lighting, sculpt meshes, or tweak keyframes, TogetherBlend packages those actions and broadcasts them to the room. When your peers make changes, you will see their updates manifest in your viewport almost instantly.

The process requires no manual saving, uploading, or merging. By tracking changes at the dependency level and enforcing strict object tracking, TogetherBlend provides a seamless, unified environment for remote 3D teams.
