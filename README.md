# Vibe Deploy Agent

The open-source build worker behind **[Vibe Deploy (vibedeploy.org)](https://vibedeploy.org)**, a one-click deployment platform for apps built with AI coding tools such as Cursor, Lovable, Bolt, Claude and ChatGPT.

Vibe Deploy is for vibe coders, non-technical founders and students who build apps with AI and don't use git. You upload a ZIP of your project on [vibedeploy.org](https://vibedeploy.org), and this agent turns it into a running app with a live web address. No Dockerfile, build command or server setup needed.

- Website: [vibedeploy.org](https://vibedeploy.org)
- Guides: [vibedeploy.org/guides](https://vibedeploy.org/guides)
- About and pricing: [vibedeploy.org/guides/about](https://vibedeploy.org/guides/about)

## What the agent does

For each deployment, the agent:

1. **Reads the ZIP** and finds every app inside it: a frontend, a backend, or both. Folders such as `node_modules`, `.git` and `venv` are skipped.
2. **Works out how to build it.** It detects the framework, the package manager, the build and start commands, the port and the runtime version. When the usual rules aren't enough, it asks an AI model to fill the gaps.
3. **Writes a Dockerfile** and builds the app in its own container. `.env` files, keys and local databases are never copied into the image.
4. **Starts the app** and checks that it answers.
5. **Connects a frontend to its backend** when both are in the same ZIP, so the browser talks to one address.
6. **Explains failures in plain words**, with suggested next steps and the environment variables that are missing. When a build fails, it can try an automatic fix to its own build settings. A change to the user's code is only proposed, and applied after the user approves it.
7. **Gives the app its address**, `name.vibedeploy.org`. The previous version keeps running until the new one is live.

## Supported apps

| Kind of app | How it runs |
|---|---|
| React and Vite | `vite build`, then served as static files, with page refresh working for client-side routes |
| Next.js | `next build`, then `next start` |
| React Router v7 and Remix | with server rendering (the default): your `build` and `start` scripts, as a Node server. With `ssr: false`: served as static files from `build/client` |
| Node.js servers (Express and others) | your `start` script, or `server.js` / `index.js` / `app.js` |
| FastAPI | `uvicorn` on port 8000, from `main.py`, `app/main.py`, `src/main.py` or `app.py` |
| Flask | `gunicorn` on port 5000 |
| Laravel | FrankenPHP, with database tables created for you |
| Static sites | served as they are |

`VITE_` and `NEXT_PUBLIC_` variables are passed in at build time, because the browser code needs them. Every other variable only reaches the running server.

## Running the agent

You only need this to run your own worker. To deploy an app, use [vibedeploy.org](https://vibedeploy.org).

Requirements: Python 3.13, [uv](https://docs.astral.sh/uv/) and Docker.

```bash
uv sync
uv run python worker.py
```

Settings, in a `.env` file next to `worker.py`:

| Name | What it is |
|---|---|
| `API_URL` | The Vibe Deploy API the worker takes jobs from |
| `WORKER_TOKEN` | The secret that lets this worker talk to the API |
| `GEMINI_API_KEY` | Optional. Lets the agent fill in unknown build settings and suggest fixes |
| `ANTHROPIC_API_KEY` | Optional. Used when Gemini fails or is busy, so unknown build settings and fixes still get an answer. Get one at https://platform.claude.com |
| `AUTO_FIX` | Optional. `off` turns automatic fixes off (default `on`) |
| `PUBLIC_DOMAIN`, `CADDY_APPS_FOLDER` | Server only. The domain apps get addresses on, and the folder of Caddy files that route them. Without these, apps keep a local address |

## Tests

The `try_*.py` files are runnable checks for each part of the agent, for example:

```bash
PYTHONPATH=src uv run python try_spa_and_public_env.py
```

Most of them build real Docker images, so Docker must be running.

---

Built by [Vibe Deploy (vibedeploy.org)](https://vibedeploy.org). Founder: Kenechukwu Okeke.
