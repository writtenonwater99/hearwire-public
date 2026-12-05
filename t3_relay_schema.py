"""Strict reply shapes for the origin-bound T3 relay commands."""

import re

import hub_store as store
from t3_text import clean, https_url


def text(limit, *, multiline=False):
    return lambda value: isinstance(value, str) and value == clean(value, limit, multiline=multiline)


def subagent_schema(*, remote_children):
    from relay_writes import fields, matches, optional, thread
    from t3_adapter import NATIVE_ID

    remote_fields = {}
    if remote_children:
        from t3_media import valid_uuid
        remote_fields["remoteChild"] = fields("environmentId threadId", environmentId=valid_uuid,
                                             threadId=thread, runId=matches(NATIVE_ID), label=text(160))
    child_fields = fields("thread title status provider", thread=optional(thread), title=text(160),
                      status=text(64), provider=text(120), id=text(512), run=text(256),
                      parentNode=text(512), origin=text(64), startedAt=text(64), completedAt=text(64),
                      updatedAt=text(64), delivery=text(64), **remote_fields)

    def subagent(child):
        return child_fields(child) and ("remoteChild" not in child or
                                        child["thread"] is None and child.get("origin") == "app_owned")

    return subagent


def t3_reply(request, data):
    from relay_writes import array, boolean, choices, fields, integer, matches, number, optional, thread
    from t3_adapter import NATIVE_ID

    listen = choices("auto", "on", "off")
    actions = choices("queue", "steer", "restart", "interrupt", "answer", "archive", "unarchive", "rename")
    metadata = dict(title=text(200), status=text(64), at=text(64))
    message = fields("type text", type=choices("user_message", "assistant_message"),
                     text=text(2000, multiline=True), **metadata)
    activity = fields("type text", type=choices("command_execution", "file_change", "subagent"),
                      text=text(500), **metadata)
    subagent = subagent_schema(remote_children=request.get("activityDetails") is True and
                               request.get("remoteChildren") is True)
    pull = fields("number url state", number=integer, url=lambda value: value == "" or bool(https_url(value)),
                  state=text(32))
    detail = fields("thread listen status actions messages activity", thread=thread, listen=listen, title=text(160),
                    status=text(64), actions=array(8, actions), messages=array(40, message), activity=array(40, activity),
                    provider=text(120), model=text(120), runtimeMode=text(64), branch=text(200),
                    worktreePath=text(1000), pullRequests=array(20, pull), subagents=array(20, subagent))
    option = fields("label description", label=text(200), description=text(500))
    native_id = matches(NATIVE_ID)
    question = fields("id header question options", id=native_id, header=text(200), question=text(800),
                      options=array(20, option), allowCustomAnswer=boolean, multiSelect=boolean, required=boolean)
    pending = fields("requestId questions", requestId=native_id, questions=array(12, question),
                     revision=matches(re.compile(r"[a-f0-9]{64}")))
    match = fields("thread title", thread=thread, title=text(160), snippet=text(240))
    completion = fields("thread title at", thread=thread, title=text(160), at=number)
    if fields("code", code=choices("unsupported", "not_found", "confirmation_required"))(data):
        return True
    op = request["op"]
    if op in ("answer", "photo") and data == {"code": "write_refused"}:
        return True
    if op == "access":
        if data == {"code": "access_unavailable"}:
            return True
        extra = {}
        if request.get("accessVersion") == 1:
            state = choices("ready", "unsupported", "unknown", "forbidden", "no_request")
            extra["states"] = fields("text photo answer", text=state, photo=state, answer=state)
        return (fields("thread runtimeMode maximum photo answer", thread=thread, runtimeMode=text(64), maximum=text(64),
                       photo=boolean, answer=boolean, text=boolean, **extra)(data)
                and data["thread"] == request.get("thread")
                and all((value == "ready") == data.get(key) for key, value in data.get("states", {}).items()))
    if op == "answer" and fields("code", code=choices("answer_unconfirmed", "question_changed", "question_closed", "thread_runtime", "access_unavailable", "bad_answer"))(data):
        return True
    if op == "attachment":
        return (fields("thread ref offset data", thread=thread, ref=native_id, offset=integer,
                       data=matches(re.compile(r"[A-Za-z0-9+/]{1,262144}={0,2}")))(data) and all(data[k] == request[k] for k in ("thread", "ref", "offset")))
    if op == "photo":
        if fields("code", code=choices("photo_runtime", "photo_prepare_failed", "photo_unconfirmed"))(data):
            return True
        return fields("ok", ok=lambda value: value is True)(data)
    if op == "detail":
        return detail(data) and data["thread"] == request.get("thread")
    if op == "questions":
        return fields("requests", requests=array(4, pending))(data)
    if op == "search":
        return fields("matches", matches=array(30, match))(data)
    if op == "list":
        native_thread = matches(store.NATIVE_THREAD)
        thread_row = fields("thread title project agent model at phase archived settled pinned parent snoozed_until",
                            thread=native_thread, title=text(160), project=text(160), agent=text(120), model=text(120),
                            at=number, phase=choices("working", "needs", "finished", "idle"),
                            archived=boolean, settled=boolean, pinned=boolean, parent=optional(native_thread),
                            snoozed_until=optional(number), subagent=boolean)
        return fields("threads nextCursor hasMore", threads=array(100, thread_row),
                      nextCursor=optional(matches(re.compile(rf"[A-Za-z0-9_-]{{1,{store.CURSOR_MAX}}}"))),
                      hasMore=boolean)(data)
    if op == "digest":
        return fields("count threads", count=integer, threads=array(50, completion))(data) and data["count"] == len(data["threads"])
    if op == "listen":
        return (fields("ok listen", ok=lambda value: value is True, listen=listen)(data)
                and data["listen"] == request.get("listen"))
    if op == "listen_state":
        return fields("listen", listen=listen)(data)
    return (actions(op) or op == "speak_digest") and fields("ok", ok=lambda value: value is True)(data)
