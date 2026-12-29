# Install — backlog

What is not built yet for installing and running Conjure across machines. The current state is
[`docs/specs/install.md`](../specs/install.md). Decided with Daniel on 2026-12-29.

---

## The machines

- **Framework desktop** (Fedora, AMD, 192 GB unified memory): the main machine. User `doberlin` is the
  development environment (installed first, today's ports, cloud keys, a copy of the Mac's data). User
  `dogmaps` is the working environment, set up later, after some development on `doberlin`.
- **Pop!_OS machine with an Nvidia GPU**, reached over the internet through Tailscale: image generation
  (ComfyUI is already set up there) and anything else that wants that GPU specifically.
- **The Mac**: today's install; kept working while that stays cheap (spec §7).

## A second install on the same machine (`dogmaps`)

- **Port ranges.** One machine-local `"ports": {"base": N}` in `settings.local.json`, every service's port
  derived from it in `config.py` (ops +0, world +10, agent +20, voice +30, plus a tailnet https port for
  the world and one for ops); no base means today's numbers. Ops passes them to what it starts; headset
  links, `serve.sh` and the doctor read them; `conjure.install --port-base N` writes it. Today's ports
  are spread over `CONJURE_PORT`, `CONJURE_URL`, `CONJURE_WORLD_URL` (body.py), `CONJURE_AGENT_URL`, ops'
  `--port`/`--tailnet-port` and voice's `--serve`. Build once `doberlin` is running on the Framework.
- **Tailscale is machine-wide**: one tailnet name, told apart by port, and only root or the one operator
  may `tailscale serve`. Serves persist, so each install's ports are set once; the installer should print
  the commands.
- **Shared model downloads**: Whisper, Kokoro, SigLIP and VLM weights are multi-GB and cached per user. A
  group-readable shared Hugging Face cache (`HF_HOME`) would save downloading everything twice.
- **Loopback is open between users**: the world and agent servers need no login on localhost. Both users
  are Daniel, so accepted for now.

## Local models (the working environment: local for nearly everything)

- **One model server for the machine** (llama.cpp's `llama-server` or Ollama, as a system service, Vulkan
  or ROCm), shared by both users: two copies of a large model would not fit beside each other. Requests
  queue, so dev testing slows the working environment.
- **The director**: `LocalLLM` (OpenAI-compatible) exists in the roster but is untried in earnest. Follow
  `docs/plans/local-llms.md` §6: `outdoor` (12 tools) first, then `builder`, measuring tool-call quality,
  hop 1 against hops 2..n, cold against warm prefix.
- **Captions and the pose judge through that server**: today `local` means transformers in-process (CPU
  torch on Linux). A backend that calls an OpenAI-compatible VLM endpoint would use the GPU via the server.
- Already local: Whisper, Kokoro, SigLIP.

## Images on the Pop!_OS machine

- An image provider that drives **ComfyUI** on the Pop!_OS machine over the tailnet (its URL a setting),
  for images and skyboxes, beside Gemini / OpenAI / xAI. Build on the workflows already set up there.
- Anything else that wants the Nvidia GPU (GPU torch for captions or embeddings, say) can live there the
  same way: a service on the tailnet with a URL in settings, not a dependency of the core install.

## Install tooling

- Merge `feat/asset-manager` and `feat/install` to `main`, so new machines clone `main` and
  `conjure.update` has something to follow.
- Starting ops at boot (a systemd user unit): declined for now.
