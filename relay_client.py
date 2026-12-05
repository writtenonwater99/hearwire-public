"""Client for the origin-bound SSH relay protocol."""
import json
import os
import subprocess
import time

_REAL_SUBPROCESS_RUN = subprocess.run


PREFIX = "hearwire-relay-v1"
COMMANDS = frozenset(("ping", "inspect", "tail-events", "tail-inbox", "forward", "register",
                      "catalog", "registry", "result", "reply", "receipt", "policy", "wake", "forward-bound"))
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
       "-o", "ConnectTimeout=3"]
ISOLATION = ["-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ClearAllForwardings=yes",
             "-o", "ForwardAgent=no", "-o", "PreferredAuthentications=publickey"]
# Refusals the hub makes before it writes anything, with the reason code the undelivered ledger uses.
NOT_ADMITTED = {"upgrade or reconnect the selected desktop relay": "relay-outdated",
                "upgrade or start the hub reply consumer": "hub-consumer-down"}


class InvalidForward(ValueError):
    pass


class NotAdmitted(OSError):
    """The hub refused a bound forward before writing it: speaking it elsewhere cannot double it."""


class BrokerOutdated(OSError):
    """The restricted broker predates forward-bound."""


class RegistryRejected(OSError):
    pass


def enabled(settings=None):
    if settings is None:
        from hook import routing
        settings = routing.settings
    return settings.get("hub_locked_down") is True


def require_owner(routing):
    if enabled(getattr(routing, "settings", {})):
        raise ValueError("run this owner command on the hub when relay SSH is locked down")


def command(verb):
    if verb not in COMMANDS:
        raise ValueError("unknown relay operation")
    return f"{PREFIX} {verb}"


def arguments(argv, verb):
    return [*argv[:-1], *ISOLATION, argv[-1], command(verb)]


def request(argv, verb, body=None, *, timeout=10):
    data = b"" if body is None else json.dumps(body, ensure_ascii=False, allow_nan=False,
                                                separators=(",", ":")).encode("utf-8")
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("relay request too large")
    kwargs = {}
    if os.name == "nt" and subprocess.run is _REAL_SUBPROCESS_RUN and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    result = subprocess.run(arguments(argv, verb), input=data, capture_output=True, timeout=timeout, **kwargs)
    if result.returncode:
        if verb in ("forward", "forward-bound", "registry"):
            try:
                error = json.loads(result.stderr).get("error")
            except (ValueError, AttributeError):
                error = None
            if verb == "registry" and error in ("request rejected", "invalid relay body"):
                raise RegistryRejected(error)
            # Only the explicit schema rejection proves dispatch did not write.
            if verb == 'forward-bound' and error in NOT_ADMITTED:
                raise NotAdmitted(error)
            if verb == 'forward-bound' and error == 'request rejected':
                raise BrokerOutdated('bound forward rejected; verify the broker supports forward-bound')
            if result.returncode == 1 and verb in ('forward-bound', 'forward') and error == "invalid relay body":
                raise InvalidForward(error)
        raise OSError(f"hub relay {verb} failed (exit {result.returncode})")
    response = json.loads(result.stdout)
    if not isinstance(response, dict) or response.get("ok") is not True:
        raise ValueError("invalid hub relay response")
    return response


def reserve_speech(routing, origin, event, session, log, *, permission=False, online_only=False, reply=None):
    """Return true when the hub handled speech or remote routing could not be verified.

    When this device is the hub's direct owner, reply["voices"] receives the voice choice the
    hub sent with that answer, unvalidated. Older hubs send none.
    When the hub refused before writing anything, reply["not_admitted"] names the reason and the
    result is false unless the event is online-only; the caller decides whether to speak it.
    Any other result the hub did not deliver names its reason in reply["undelivered"]."""
    from pathlib import Path

    reply = {} if reply is None else reply

    def undelivered(reason, result):
        reply["undelivered"] = reason
        return result

    try:
        body = dict(event=event, session=json.loads(session) if session else None)
        if routing.settings.get("hub_serve") and not routing.host:
            from relay_writes import dispatch
            response = dispatch(Path.home() / routing.directory, origin, "forward", body, local=True)
        else:
            from ssh_spool import ordinary_reply
            verb = 'forward-bound' if ordinary_reply(event) else 'forward'
            deadline = time.monotonic() + 6
            try:
                response = request([*SSH, routing.host], verb, body, timeout=6)
            except InvalidForward:
                remaining = deadline - time.monotonic()
                if event.pop("_playback_id", None) is None or remaining <= 0:
                    log("restricted forward: invalid relay body")
                    return undelivered("invalid", online_only or verb == 'forward-bound')
                try:
                    response = request([*SSH, routing.host], verb, body, timeout=remaining)
                except InvalidForward:
                    log("restricted forward: invalid relay body after retry")
                    return undelivered("invalid", online_only or verb == 'forward-bound')
                except NotAdmitted:
                    raise
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    log(f"restricted forward compatibility retry: {exc}")
                    return undelivered("uncertain", online_only or not permission)
        handled = response.get("handled") is not False
        if not handled and "voices" in response:
            reply["voices"] = response["voices"]
        return handled
    except NotAdmitted as exc:
        log(f"restricted forward: {exc}")
        reply["not_admitted"] = NOT_ADMITTED.get(str(exc), "hub-incompatible")
        return online_only
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log(f"restricted forward: {exc}")
        return undelivered("hub-outdated" if isinstance(exc, BrokerOutdated) else "uncertain",
                           online_only or not permission)
