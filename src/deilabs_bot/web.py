"""Flask web dashboard for current DeiLabs presence status."""

from __future__ import annotations

import os
from datetime import datetime, timezone

from flask import Flask, jsonify, render_template_string

from .presence import format_local, group_by_lab, load_presence

PAGE_TEMPLATE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="{{ refresh_seconds }}">
  <title>{{ title }}</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f5f7fb;
      --card: #ffffff;
      --text: #1b2430;
      --muted: #5b6472;
      --inside: #0f766e;
      --border: #dbe2ea;
      --warn-bg: #fff4d6;
      --warn-text: #7a4b00;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #12161c;
        --card: #1b212a;
        --text: #e6eaf0;
        --muted: #9aa5b4;
        --inside: #4fd1c0;
        --border: #2d3642;
        --warn-bg: #3a2e10;
        --warn-text: #ffd98a;
      }
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: system-ui, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
    }
    main { max-width: 760px; margin: 0 auto; padding: 28px 16px 40px; }
    h1 { margin: 0; font-size: 1.5rem; }
    h2 { margin: 28px 0 10px; font-size: 1.05rem; }
    h3 { margin: 0; padding: 12px 16px; font-size: 0.95rem; border-bottom: 1px solid var(--border); }
    .muted { color: var(--muted); font-size: 0.9rem; margin: 6px 0 0; }
    .warning {
      margin: 18px 0 0;
      padding: 12px 16px;
      border-radius: 10px;
      background: var(--warn-bg);
      color: var(--warn-text);
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      margin-bottom: 12px;
    }
    ul { list-style: none; margin: 0; padding: 0; }
    li {
      display: flex;
      justify-content: space-between;
      gap: 16px;
      padding: 10px 16px;
      overflow-wrap: anywhere;
    }
    li + li { border-top: 1px solid var(--border); }
    .inside h2, .inside .name { color: var(--inside); font-weight: 600; }
    .time { color: var(--muted); font-size: 0.9rem; white-space: nowrap; }
    .empty { margin: 0; padding: 16px; color: var(--muted); }
  </style>
</head>
<body>
  <main>
    <h1>{{ title }}</h1>
    <p class="muted">Page loaded at {{ generated_at }} · last check {{ presence.last_check or 'never' }}</p>
    {% if presence.stale %}
    <p class="warning" role="status">The bot has stopped updating this page, so it may be out of date.</p>
    {% endif %}

    <section class="inside">
      <h2>In the lab today ({{ presence.inside | length }})</h2>
      {% for lab, people in labs %}
      <div class="card">
        <h3>{{ lab }}</h3>
        <ul>
          {% for person in people %}
          <li>
            <span class="name">{{ person.name }}</span>
            {% if person.since %}<span class="time">since {{ person.since }}</span>{% endif %}
          </li>
          {% endfor %}
        </ul>
      </div>
      {% else %}
      <div class="card"><p class="empty">Nobody has been seen in the lab today.</p></div>
      {% endfor %}
    </section>

    {% for heading, people in others if people %}
    <section>
      <h2>{{ heading }} ({{ people | length }})</h2>
      <ul class="card">
        {% for person in people %}
        <li>
          <span>{{ person.name }}</span>
          <span class="time">updated {{ person.updated }}</span>
        </li>
        {% endfor %}
      </ul>
    </section>
    {% endfor %}

    <p class="muted">Exits are only tracked when made with the bot's /exit command.</p>
  </main>
</body>
</html>
"""


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["DEILABS_WEB_TITLE"] = os.getenv(
        "DEILABS_WEB_TITLE",
        "DeiLabs Presence Dashboard",
    )
    app.config["DEILABS_WEB_REFRESH_SECONDS"] = int(
        os.getenv("DEILABS_WEB_REFRESH_SECONDS", "300")
    )

    @app.get("/")
    def index():
        now = datetime.now(timezone.utc)
        presence = load_presence(now)
        return render_template_string(
            PAGE_TEMPLATE,
            title=app.config["DEILABS_WEB_TITLE"],
            refresh_seconds=app.config["DEILABS_WEB_REFRESH_SECONDS"],
            generated_at=format_local(now, now),
            presence=presence,
            labs=group_by_lab(presence["inside"]),
            others=[
                ("Status unknown", presence["unknown"]),
                ("Not in the lab", presence["outside"]),
            ],
        )

    @app.get("/api/status")
    def api_status():
        now = datetime.now(timezone.utc)
        return jsonify({"generated_at": now.isoformat(), **load_presence(now)})

    @app.get("/health")
    def health():
        return jsonify({"ok": True}), 200

    return app


def main() -> None:
    app = create_app()
    host = os.getenv("DEILABS_WEB_HOST", "127.0.0.1")
    port = int(os.getenv("DEILABS_WEB_PORT", "8080"))
    app.run(host=host, port=port, debug=False)


if __name__ == "__main__":
    main()
