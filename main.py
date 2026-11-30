"""Serve one lab's Prolific experiment from its working directory."""
import hmac
import json
import logging
import os
import time
import re
import sqlite3
import tempfile
from functools import wraps
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from uuid import UUID
from urllib.parse import urlencode

import pandas as pd
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, abort, redirect, render_template_string, request, session
from werkzeug.exceptions import HTTPException

import DataManager as dm

MAX_TIME = int(os.environ.get("MAX_TIME", "3600"))
logging.Formatter.converter = time.gmtime
logging.basicConfig(filename=os.environ.get("LOG_FILE", "app.log"), level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ")
logging.getLogger("apscheduler").setLevel(logging.WARNING)
log = logging.getLogger("study")


def event(name, level=logging.INFO, **fields):
    log.log(level, " ".join([f"event={name}"] + [f"{k}={v}" for k, v in fields.items()]))


df = pd.read_csv('data.csv')
app = Flask(__name__)
app.config.update(SECRET_KEY=os.environ["FLASK_SECRET_KEY"], SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "1")
if not app.secret_key:
    raise RuntimeError("Set a nonempty FLASK_SECRET_KEY for this lab.")
RAW_COLUMNS = {c.strip() for c in os.environ.get("RAW_COLUMNS", "").split(",") if c.strip()}
if RAW_COLUMNS - set(df.columns):
    raise RuntimeError(f"RAW_COLUMNS not in data.csv: {sorted(RAW_COLUMNS - set(df.columns))}")
ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
TOKEN = re.compile(r"\$\{([\w.-]+)\}")


class ConsentAcknowledgements(HTMLParser):
    """Read the required acknowledgements from the form actually offered."""
    def __init__(self):
        super().__init__()
        self.values = []

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if (tag == "input" and fields.get("type") == "checkbox"
                and fields.get("name") == "consent_ack" and "required" in fields):
            self.values.append(fields.get("value", "on"))


def researcher_only(view):
    @wraps(view)
    def protected(*args, **kwargs):
        code = os.environ.get("LAB_ADMIN_CODE", "")
        supplied = request.args.get("code", "")
        if not code or not hmac.compare_digest(code.encode(), supplied.encode()):
            abort(404)
        return view(*args, **kwargs)
    return protected


@app.errorhandler(HTTPException)
def refused(error):
    participant = session.get("consented") or session.get("offered") or [request.args.get("PROLIFIC_PID", ""), request.args.get("SESSION_ID", "")]
    event("refused", logging.WARNING, status=error.code, method=request.method, path=request.path,
          pid=participant[0], session=participant[1], reason=repr(error.description))
    return error


@app.after_request
def private_response(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def task_page(row_index, task_id, participant=None):
    if not 0 <= row_index < len(df):
        abort(404)
    # Only lab-authored template text is evaluated as Jinja.
    template = render_template_string(Path('templates/interface.html').read_text())
    values = df.iloc[row_index].to_dict()
    values["task_id"] = task_id
    def fill(m):
        if m[1] not in values:
            return m[0]
        return str(values[m[1]]) if m[1] in RAW_COLUMNS else escape(str(values[m[1]]), quote=True)
    page = TOKEN.sub(fill, template)
    if participant:
        pid, sid, _ = participant
        page += (f'<input type="hidden" id="prolific_pid" value="{escape(pid)}">'
                 f'<input type="hidden" id="session_id" value="{escape(sid)}">')
    return page


@app.route('/study/', methods=['GET', 'POST'])
def study():
    pid = request.args.get('PROLIFIC_PID', '')
    sid = request.args.get('SESSION_ID', '')
    study_id = request.args.get('STUDY_ID', '')
    if not ID.fullmatch(pid) or not ID.fullmatch(sid) or (study_id and not ID.fullmatch(study_id)):
        abort(400, "Please open the study using your Prolific link.")
    expected_study = os.environ.get("PROLIFIC_STUDY_ID")
    if expected_study and study_id != expected_study:
        abort(400, "This link belongs to a different study.")
    participant = [pid, sid, study_id]
    if request.method == "POST":
        if session.get("consented") == participant and request.form.get("decision") == "accept":
            return redirect(request.full_path, code=303)
        if session.get("offered") != participant:
            abort(403, "Please reopen the consent form using your Prolific link.")
        decision = request.form.get("decision")
        if decision not in ("accept", "decline"):
            abort(400, "Select a consent decision.")
        if decision == "accept":
            offered = set(session.get("consent_ack", []))
            if not offered.issubset(request.form.getlist("consent_ack")):
                abort(400, "Please return to the form to review each consent statement.")
        session.clear()
        event("consent_" + decision, pid=pid, session=sid)
        if decision == "decline":
            return "You have declined to participate. You can now return the study on Prolific."
        session["consented"] = participant
        return redirect(request.full_path, code=303)

    if session.get("consented") != participant:
        consent = Path("templates/consent.html")
        if not consent.is_file():
            abort(503, "The consent form is not yet available. Please contact the lab.")
        session.clear()
        session["offered"] = participant
        page = consent.read_text()
        checks = ConsentAcknowledgements()
        checks.feed(page)
        session["consent_ack"] = checks.values
        event("consent_shown", pid=pid, session=sid, study=study_id)
        return page
    try:
        receipts_db = os.environ.get("NO_TASKS_RECEIPTS_DB", "database.db")
        issued_code = dm.get_no_tasks_completion(pid, sid, study_id, receipts_db)
        # A submission already given a no-task code stays on its receipt page,
        # including when assignments later expire or new tasks are added.
        task = None if issued_code else dm.allocate_task(pid, sid)
        if task is None:
            code = issued_code or os.environ.get("NO_TASKS_COMPLETION_CODE", "").strip()
            if not code:
                return ("No tasks available. Please contact the lab through Prolific. "
                        "Please do not accept any more tasks for this study."), 409
            page = Path("templates/no_tasks.html").read_text()
            code = issued_code or dm.claim_no_tasks_completion(pid, sid, study_id, code, receipts_db)
            completion_url = None
            if code:
                completion_url = "https://app.prolific.co/submissions/complete?" + urlencode({"cc": code})
            event("no_task", pid=pid, session=sid, code_issued=bool(code), repeat=bool(issued_code))
            # Resolve templates from the active study directory, like the questionnaire.
            return render_template_string(page, code=code, completion_url=completion_url), 200 if code else 409
    except (sqlite3.Error, OSError):
        log.exception("event=allocation_failed pid=%s session=%s", pid, sid)
        abort(503, "Unable to open the task. Please try again.")
    task_id, task_number = task
    event("task_shown", pid=pid, session=sid, task_id=task_id, task_number=task_number)
    return task_page(task_number - 1, task_id, participant)


@app.route('/', methods=['GET', 'POST'])
def index():
    if request.method == "GET":
        return "Nothing Here."
    answers = request.get_json()
    if not isinstance(answers, dict):
        abort(400)
    task_id = answers.get("task_id")
    try:
        if not isinstance(task_id, str) or str(UUID(task_id)) != task_id:
            abort(400)
    except ValueError:
        abort(400)
    participant = session.get("consented")
    if not participant or participant[:2] != [answers.get("prolific_pid"), answers.get("session_id")]:
        abort(403, "Please reopen the study from Prolific in the same browser.")
    try:
        if not dm.complete_task(task_id, answers, *participant[:2]):
            abort(409, "This response does not match the assignment or its saved answers.")
        # Keep the original JSON export. If disk I/O fails, an identical retry
        # can repair the export from the already committed submission.
        directory = Path("data") / task_id
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory, delete=False, mode="w") as tmp:
            try:
                json.dump(answers, tmp)
                tmp.close()
                os.replace(tmp.name, directory / f"{task_id}.json")
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        more_tasks_available = dm.completion_has_more_tasks(task_id)
    except (OSError, sqlite3.Error):
        log.exception("event=save_failed task_id=%s pid=%s", task_id, participant[0])
        return {"result": "Unable to confirm save. Retry with the same answers."}, 503
    event("submitted", pid=participant[0], session=participant[1], task_id=task_id,
          more_tasks=more_tasks_available)
    return {"result": "OK", "more_tasks_available": more_tasks_available}


@app.route('/row/<int:row_id>', methods=['GET', 'POST'])
@researcher_only
def row(row_id):
    return task_page(row_id, row_id)


@app.get('/tasksallocated')
@researcher_only
def allocated():
    return dm.get_all_tasks()


@app.get('/results/<task_id>')
@researcher_only
def results(task_id):
    result = dm.get_specific_result(task_id)
    if result is None:
        abort(404)
    return app.response_class(str(result), mimetype="text/plain")


@app.get('/abdn')
@researcher_only
def check_abandonment():
    dm.expire_tasks(MAX_TIME)
    return dm.get_all_tasks()


scheduler = BackgroundScheduler()
def expire():
    freed = dm.expire_tasks(MAX_TIME)
    if freed:
        event("expired", freed=freed, max_time=MAX_TIME)


scheduler.add_job(expire, "interval", seconds=min(60, MAX_TIME))
scheduler.start()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8101")))
