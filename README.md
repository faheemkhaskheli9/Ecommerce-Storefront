# Marketday Storefront MVP

A responsive, dependency-free prototype for a multi-store selling platform. It runs entirely in the browser so you can evaluate the core shop workflow without setting up a server.

## Run locally

Open `index.html` in a modern browser, or serve the folder over localhost:

```bash
python -m http.server 8000
```

Then visit `http://localhost:8000`. Camera, microphone, and clipboard access generally require HTTPS or localhost. Product and message demo data is saved in this browser's local storage. Use the store switcher to toggle between two sample shop workspaces.

## Included in this MVP

- Responsive owner dashboard and customer-facing storefront preview.
- Multiple isolated shop workspaces and a product catalog per shop.
- Add products, prices, categories, descriptions, and product images.
- Choose an image or open a camera capture control on supported devices. Images are resized before local storage.
- Search the product catalog and copy a demo storefront URL.
- Local customer conversation UI, text messages, and photo attachments.
- Audio or video device preview after an explicit join action.
- Optional browser recording via `MediaRecorder`; the recording downloads to the device when stopped.
- Microphone and camera toggles; tracks stop when the call window closes.

## Current limitations

This is a front-end prototype, not a production commerce service. Workspaces, catalog entries, messages, and photos are local to one browser. There is no account system, shared database, real checkout, inventory/order processing, remote customer delivery, or payment integration.

Audio/video currently starts a local device preview only. Connecting two users requires a backend for authenticated call invitations and WebRTC signaling, plus a TURN relay for restrictive networks. Do not present this preview as a connected call. Recording captures only the local stream in this prototype and does not include a remote participant. Before production recording, obtain and retain consent from every participant, show persistent recording status, define retention/deletion rules, and follow the applicable privacy laws.

## Suggested implementation phases

1. **Production foundation:** choose a backend, tenant-aware authentication, database, object storage, migrations, validation, and automated tests. Enforce tenant isolation in every server query and authorization check.
2. **Store operations:** public tenant domains/slugs, product CRUD, image uploads, inventory, cart, checkout, payment provider, order notifications, and owner order management.
3. **Customer messaging:** authenticated conversations, real-time delivery (WebSocket or managed equivalent), attachments stored privately, unread state, and notifications.
4. **Audio/video:** WebRTC offer/answer and ICE signaling, STUN/TURN configuration, call invitations and permissions, reconnection/error states, and browser/device compatibility tests.
5. **Recording:** explicit per-call consent, visible recording controls for all participants, secure uploads, access control, retention/deletion, and audit events. Recording should remain off by default.
6. **Launch readiness:** rate limiting, abuse reporting, backup/recovery, accessibility, security review, deployment, and observability.

## Files

- `index.html` — dashboard, product editor, storefront, messages, and call dialogs.
- `styles.css` — responsive visual system.
- `app.js` — local demo state and browser interactions.
