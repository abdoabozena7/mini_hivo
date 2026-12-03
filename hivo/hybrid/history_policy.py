"""Evidence lifetimes and bounded observation projections, independent of models.

Projection is not verification: critical fields are copied, never inferred as PASS.
Unknown/irreducible observations remain explicit budget errors in the caller.
"""
import copy
import hashlib
import json
import re

SOURCE_TOOLS = frozenset({"read_file", "search_code", "code_intel", "list_files"})
MUTATION_TOOLS = frozenset({"dispatch_worker", "edit_file", "write_file", "delete_file",
    "edit_search_replace", "edit_unified_diff", "edit_line_range", "checkpoint"})
# These are diagnostic/source bodies, not outcomes. Scalar status/boolean/code,
# identities, paths, counts, and all unknown fields are retained verbatim.
DIAGNOSTIC_FIELDS = frozenset({"stdout", "stderr", "unified_diff", "diff_summary",
    "updated_window", "details", "traceback", "stacktrace", "debug", "logs", "syntax_error", "diagnostics", "error", "hint"})


def content_cost(value):
    """Exact encoded JSON-string cost, including quote/backslash escaping."""
    serialized=json.dumps(value,ensure_ascii=False)
    return len(serialized),len(serialized.encode("utf-8"))


def smaller(new, old):
    a,b=content_cost(new),content_cost(old)
    return a[0]<=b[0] and a[1]<=b[1] and a!=b


def observation_tool(message):
    if message.get("role") == "tool":
        return message.get("name")
    if message.get("role") == "user":
        match = re.match(r'^<tool_observation tool="([A-Za-z_][A-Za-z0-9_]*)" untrusted_data="true">\n', message.get("content", ""))
        return match.group(1) if match else None
    return None


def decode(message):
    raw = message.get("content", "")
    prefix = f'<tool_observation tool="{observation_tool(message) or ""}" untrusted_data="true">\n'
    suffix = '\n</tool_observation>'
    wrapped = raw.startswith(prefix) and raw.endswith(suffix)
    try:
        value = json.loads(raw[len(prefix):-len(suffix)] if wrapped else raw)
    except RecursionError as exc:
        raise ValueError("Tool observation nesting exceeds safe parsing depth") from exc
    if not isinstance(value, dict) or type(value.get("ok")) is not bool:
        raise ValueError("Unrecognized tool observation")
    return value, wrapped


def encode(message, envelope, wrapped):
    if wrapped:
        from hivo.tools import format_tool_observation
        return format_tool_observation(observation_tool(message), envelope)
    return json.dumps(envelope, ensure_ascii=False)


def arguments(call):
    args = call.get("function", {}).get("arguments", {})
    try:
        value = json.loads(args) if isinstance(args, str) else args
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def outcomes(group):
    """Pair observations by IDs, never by arrival order within a tool batch."""
    results = {m.get("tool_call_id"):m for m in group if m.get("role") == "tool"}
    native = [call for message in group for call in message.get("tool_calls", [])]
    if native:
        pairs = [(call["function"]["name"], arguments(call), results.get(call.get("id"))) for call in native]
    else:
        # Reuse the real adapters rather than guessing alternate call syntaxes.
        from hivo.tools.protocol import ToolProtocolAdapter
        parsed = []
        for protocol in ("grammar_json", "xml_tags"):
            attempts = ToolProtocolAdapter(protocol).parse_response(group[0].get("content", ""))
            if attempts and all(not call.parse_error for call in attempts):
                parsed = attempts
                break
        observations = [m for m in group[1:] if observation_tool(m)]
        if not parsed:
            return
        if len(parsed) != len(observations) or any(call.name != observation_tool(msg) for call,msg in zip(parsed,observations)):
            raise ValueError("Invalid history: non-native tool call/result mismatch")
        pairs = [(call.name, call.arguments if isinstance(call.arguments,dict) else {}, msg) for call,msg in zip(parsed,observations)]
    for name, args, result in pairs:
        if result is not None:
            try:
                envelope, _ = decode(result)
            except (ValueError, TypeError):
                envelope = None
            yield name, args, result, envelope


def valid_outcome(envelope):
    if envelope is None:
        return False
    data = envelope.get("data")
    if not isinstance(data, dict):
        return False
    projection = data.get("history_projection", {})
    if isinstance(projection, dict) and projection.get("unavailable_structured_fields"):
        return False
    if data.get("fresh") is False or data.get("is_fresh") is False or data.get("stale") is True:
        return False
    for key in ("passed", "verified", "accepted", "success"):
        if key in data and type(data[key]) is not bool:
            return False
    if "stdout" in data and not isinstance(data["stdout"],str):
        return False
    if "exit_code" in data:
        if type(data["exit_code"]) is not int or data.get("timed_out"):
            return False
        stdout = data.get("stdout", "")
        if isinstance(stdout, str) and stdout.lstrip().startswith(("{", "[")):
            try:
                structured = json.loads(stdout)
                if isinstance(structured, dict) and any(
                    key in structured and type(structured[key]) is not bool
                    for key in ("passed", "verified", "accepted", "success")
                ):
                    return False
            except (ValueError, RecursionError):
                return False
        return True
    return any(type(data.get(key)) is bool for key in ("passed", "verified", "accepted", "success"))


def retention(groups, tool_effects=None):
    """Protect current plan, outstanding outcomes and post-mutation grounding."""
    protected = {len(groups)-1}
    protected.update(i for i,g in enumerate(groups) if any(
        m.get("role") in {"system","developer"} or
        m.get("role")=="user" and observation_tool(m) is None
        for m in g))
    plan_attempt = plan_valid = None
    mutation_attempts = {}; mutation_valid = {}
    cutoff = -1
    tool_effects = tool_effects or {}
    last_attempt = {}; last_valid = {}
    for index, group in enumerate(groups):
        for name, args, message, envelope in outcomes(group):
            if name in MUTATION_TOOLS or tool_effects.get(name) in {"write", "exec"} or name == "run_command":
                cutoff = index
            if name == "update_plan":
                plan_attempt = index
                if (envelope is not None and envelope["ok"] is True
                    and isinstance(envelope.get("data"),dict)
                    and isinstance(envelope["data"].get("steps",args.get("steps")),list)):
                    plan_valid = index
            elif name in MUTATION_TOOLS or tool_effects.get(name) == "write":
                data = envelope.get("data", {}) if envelope is not None else {}
                targets = args.get("target_files")
                paths = {p for p in targets if isinstance(p,str)} if isinstance(targets,list) else set()
                if isinstance(args.get("path"), str): paths.add(args["path"])
                if isinstance(data, dict):
                    modified = data.get("modified_files")
                    if isinstance(modified,list): paths.update(p for p in modified if isinstance(p,str))
                    if isinstance(data.get("path"), str): paths.add(data["path"])
                for path in paths or {name}:
                    mutation_attempts[path] = index
                    if (envelope is not None and envelope["ok"] and isinstance(data,dict)
                        and data.get("syntax_ok") is not False and data.get("rolled_back") is not True
                        and (data.get("status") is None or
                             isinstance(data.get("status"),str) and data["status"] in {"done","completed","success","accepted"})):
                        mutation_valid[path] = index
            elif name not in SOURCE_TOOLS:
                # Include cwd, profile, target and every other argument in the
                # identity. A different command/route cannot replace a failure.
                data = envelope.get("data", {}) if envelope is not None else {}
                identity = {}
                if isinstance(data, dict):
                    identity = {k:data[k] for k in ("profile", "route", "target", "target_dir", "verification_profile") if k in data}
                    try:
                        structured = json.loads(data.get("stdout", ""))
                        if isinstance(structured, dict):
                            identity.update({k:structured[k] for k in ("profile", "route", "target", "target_dir", "verification_profile") if k in structured})
                    except (ValueError, TypeError):
                        pass
                key = (name, json.dumps([args, identity], sort_keys=True, ensure_ascii=False))
                last_attempt[key] = index
                if valid_outcome(envelope):
                    last_valid[key] = index
    protected.update(last_attempt.values()); protected.update(last_valid.values())
    protected.update(mutation_attempts.values()); protected.update(mutation_valid.values())
    for index in (plan_attempt, plan_valid):
        if index is not None:
            protected.add(index)
    # A newest inspection error already carries its own feedback. Do not pin a
    # second old batch as well; bounded cached source can still be retained.
    newest_is_inspection = bool(groups) and any(name in SOURCE_TOOLS for name, *_ in outcomes(groups[-1]))
    if not newest_is_inspection:
        for index in range(len(groups)-1, cutoff, -1):
            if any(name in SOURCE_TOOLS and env is not None and env["ok"]
                   for name, args, msg, env in outcomes(groups[index])):
                protected.add(index)
                break
    return protected, cutoff, plan_valid


def mission_for(groups, root_mission):
    _, _, index = retention(groups)
    if index is not None:
        for name, args, msg, env in outcomes(groups[index]):
            if name == "update_plan" and env is not None and env["ok"]:
                data = env.get("data")
                steps = data.get("steps",args.get("steps",[])) if isinstance(data,dict) else []
                step = next((s for s in steps if isinstance(s, dict) and s.get("status") == "in_progress"), None)
                if step:
                    return json.dumps(step, ensure_ascii=False)
    return root_mission


def _bounded(value, omissions, unavailable, path="data", key=""):
    if isinstance(value, dict):
        return {k:_bounded(v, omissions, unavailable, path+"."+k, k) for k,v in value.items()}
    if isinstance(value, list):
        return [_bounded(v, omissions, unavailable, path+f"[{i}]", key) for i,v in enumerate(value)]
    if isinstance(value, str) and key in DIAGNOSTIC_FIELDS and len(value) > 240:
        # Parse complete structured diagnostics before reducing textual detail.
        # Malformed JSON is never shortened into syntactically plausible JSON.
        if value.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                omissions.append(path)
                unavailable.append(path)
                return "UNAVAILABLE_STRUCTURED_OUTCOME: malformed original body; no PASS can be inferred."
            if isinstance(parsed, (dict, list)):
                projected = _bounded(parsed, omissions, unavailable, path, "")
                return json.dumps(projected, ensure_ascii=False)
        omissions.append(path)
        if key == "updated_window":
            # No partial Hashline anchors: include only complete original lines.
            return "\n".join(value.splitlines()[:2])
        return value[:80] + "\n[diagnostic body omitted; see history_projection]\n" + value[-80:]
    return value


def project_receipt(message):
    """Bound diagnostics only; preserve status, codes, booleans and identities."""
    try:
        envelope, wrapped = decode(message)
    except (ValueError, TypeError):
        return False
    data = envelope.get("data")
    if not isinstance(data,dict):return False
    prior=data.get("history_projection",{})
    if not isinstance(prior,dict) or prior.get("partial_diagnostics"):
        return False
    omissions = []; unavailable = []
    try:
        projected = _bounded(data, omissions, unavailable)
    except RecursionError:
        return False
    for key in ("error", "hint"):
        if isinstance(envelope.get(key),str) and len(envelope[key])>240:
            envelope[key] = _bounded(envelope[key], omissions, unavailable, key, key)
    if not omissions:
        return False
    projected["history_projection"] = {**prior,
        "omitted_diagnostic_fields": omissions,
        "original_sha256": prior.get("original_sha256") or hashlib.sha256(message["content"].encode("utf-8")).hexdigest(),
        "original_chars":len(message["content"]),
        "partial_diagnostics":True,
        "unavailable_structured_fields":unavailable,
    }
    envelope["data"] = projected
    envelope["truncated"] = True
    envelope["hint"] = (str(envelope.get("hint") or "") +
        " Diagnostic/source bodies are partial in this history view; outcomes unchanged. "
        "Do not infer missing checks passed. Re-read source for fresh anchors before editing.")
    rendered = encode(message, envelope, wrapped)
    if not smaller(rendered,message["content"]):
        return False
    message["content"] = rendered
    return True


def project_collection(message, mission):
    """Discovery/outline views have explicit omitted-entry counts, not fake completeness."""
    try:
        envelope, wrapped = decode(message)
        data = envelope["data"]
        if envelope["ok"] is not True or not isinstance(data, dict):
            return False
        collections = []
        def visit(container):
            if isinstance(container, dict):
                for key, value in container.items():
                    if key in {"entries", "files", "symbols", "matches"} and isinstance(value,list) and len(value)>1:
                        collections.append((len(json.dumps(value,ensure_ascii=False)),container,key))
                    if key != "history_projection": visit(value)
            elif isinstance(container,list):
                for value in container: visit(value)
        visit(data)
        if not collections: return False
        _, container, key = max(collections,key=lambda item:item[0])
        items=container[key];cap=max(1,len(items)//2)
        container[key]=items[:cap]
        meta=container.setdefault("history_projection",{})
        meta.setdefault("original_entry_count",len(items))
        meta["returned_entry_count"]=len(container[key])
        meta["omitted_entries"]=meta["original_entry_count"]-len(container[key])
        returned_count={"files":"file_count","symbols":"symbol_count","matches":"match_count"}.get(key)
        if returned_count in container: container[returned_count]=len(container[key])
        envelope["truncated"] = True
        envelope["hint"] = "Partial discovery/outline view; refine the path or symbol query for omitted entries."
        rendered = encode(message, envelope, wrapped)
        if not smaller(rendered,message.get("content", "")): return False
        message["content"] = rendered
        return True
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def ledger_entries(groups, indices, original_groups=None):
    """Semantic state for evicted *complete* exchanges; never synthetic tool calls.

    Only validated envelopes can be carried this way. Latest protocol exchange
    stays native. Full original observations remain in the caller's transcript.
    """
    entries = []
    for index in sorted(indices):
        if any(m.get("role") in {"system","developer"} or
               m.get("role")=="user" and observation_tool(m) is None for m in groups[index]):
            return None
        found = list(outcomes(groups[index]))
        if not found or any(envelope is None for _,_,_,envelope in found):
            return None
        originals = list(outcomes(original_groups[index])) if original_groups is not None else found
        for position, (name, args, message, envelope) in enumerate(found):
            original_message = originals[position][2]
            projected = copy.deepcopy(message)
            project_receipt(projected)
            envelope, _ = decode(projected)
            args = copy.deepcopy(args)
            omitted = {}
            # Completed delegation context is source/diagnostic input, not an
            # outcome. Preserve task and targets; reference bulky input by hash.
            if name == "dispatch_worker" and isinstance(args.get("context"), str):
                context = args.pop("context")
                omitted["context"] = {"chars":len(context), "sha256":hashlib.sha256(context.encode()).hexdigest()}
            if name == "update_plan" and isinstance(envelope.get("data"),dict) and isinstance(envelope["data"].get("steps"),list):
                args.pop("steps", None)  # canonical normalized plan is retained in receipt
            entries.append({"exchange":index, "tool":name, "call_id":message.get("tool_call_id"),
                "arguments":args, "omitted_inputs":omitted, "receipt":envelope,
                "original_sha256":hashlib.sha256(original_message["content"].encode()).hexdigest()})
    return entries


def source_proposal(message, mission, select_window):
    """Return a smaller valid source view or None. Every step must save bytes."""
    name = observation_tool(message)
    candidate = copy.deepcopy(message)
    try:
        envelope, wrapped = decode(candidate)
        data = envelope.get("data")
        if not envelope["ok"] or not isinstance(data,dict): return None
        if "declaration_index" in data:
            del data["declaration_index"]
        elif name == "read_file":
            lines=data["content"].split("\n")
            candidate=source_read_view(message,max(1,len(lines)//2))
            if candidate is None:return None
            return candidate if smaller(candidate["content"],message.get("content", "")) else None
        elif name == "search_code":
            matches=data["matches"]
            if data["match_count"]!=len(matches):return None
            choices=[]
            for hit in matches:
                lines=hit["context"].split("\n");anchor=hit["anchor"]
                center=next((i for i,line in enumerate(lines) if line.startswith(anchor+"|")),None)
                if (center is not None and len(lines)>1 and type(hit.get("line")) is int
                    and re.fullmatch(str(hit["line"])+r":[0-9a-f]+",anchor)
                    and all(re.match(r"^\d+:[0-9a-f]+\|",line) for line in lines)):
                    choices.append((len(hit["context"]),hit,lines,center))
            if not choices:return None
            _,hit,lines,center=max(choices,key=lambda item:item[0]);cap=max(1,len(lines)//2)
            start=max(0,min(center-cap//2,len(lines)-cap));hit["context"]="\n".join(lines[start:start+cap])
            envelope["truncated"]=True
            envelope["hint"]="Partial search context; all returned matches, anchors and counts retained."
        elif name in {"code_intel","list_files"}:
            return candidate if project_collection(candidate,mission) else None
        else:return None
        candidate["content"]=encode(candidate,envelope,wrapped)
        if smaller(candidate["content"],message.get("content", "")):
            return candidate
    except (ValueError,KeyError,TypeError,AttributeError):
        return None
    return None


def annotate_prior_verification(groups, tool_effects=None):
    """Keep historical PASS/FAIL explicit, without calling it fresh after writes."""
    tool_effects=tool_effects or {}
    latest_write=-1
    for index, group in enumerate(groups):
        if any(name in MUTATION_TOOLS or tool_effects.get(name)=="write" for name,*_ in outcomes(group)):
            latest_write=index
    for index,group in enumerate(groups):
        if index>=latest_write: continue
        for name,args,message,envelope in outcomes(group):
            if name in SOURCE_TOOLS | MUTATION_TOOLS | {"update_plan"} or envelope is None:
                continue
            if not isinstance(envelope.get("data"),dict):continue
            meta=envelope["data"].setdefault("history_projection",{})
            if not isinstance(meta,dict):continue
            meta.setdefault("original_sha256",hashlib.sha256(message["content"].encode()).hexdigest())
            meta["precedes_recorded_mutation"]=True
            # Never infer a new fresh/verified/PASS value from chronology.
            _,wrapped=decode(message)
            message["content"]=encode(message,envelope,wrapped)


def source_read_view(message, cap):
    """Exact prefix of the observed range, never a relevance-selected replacement."""
    try:
        envelope,wrapped=decode(message)
        data=envelope["data"]
        lines=data["content"].split("\n")
        start,end,total=data["start_line"],data["end_line"],data["total_lines"]
        if (observation_tool(message)!="read_file" or envelope["ok"] is not True
            or any(type(v) is not int for v in (start,end,total)) or start<1 or end>total
            or len(lines)!=end-start+1 or not lines
            or any(not re.match(r"^"+str(start+i)+r":[0-9a-f]+\|",line) for i,line in enumerate(lines))):return None
        candidate=copy.deepcopy(message)
        if cap>=len(lines):return candidate
        if cap<1:return None
        data["content"]="\n".join(lines[:cap]);data["end_line"]=start+cap-1
        data.pop("declaration_index",None)
        envelope["truncated"]=True
        envelope["hint"]=f"Omitted lines are not shown. Continue read_file(start_line={data['end_line']+1}) only if needed."
        candidate["content"]=encode(candidate,envelope,wrapped)
        return candidate
    except (ValueError,KeyError,TypeError,AttributeError):return None


def refill_source_details(message, original, fits):
    """Expand search contexts and ordered discovery lists using the final budget.

    Original observations are the only source of restored data. Never create new
    matches, claims, anchors, or counts. A larger view is committed only if it fits.
    """
    try:
        envelope,wrapped=decode(message)
        full,_=decode(original)
        if envelope["ok"] is not True or full["ok"] is not True:return
        name=observation_tool(message)
        def grow(container,key,values,make_value,update=lambda c,n:None):
            old=container[key]
            low=len(old.split("\n")) if isinstance(old,str) else len(old)
            high=len(values)
            best=copy.deepcopy(envelope)
            while low<high:
                cap=(low+high+1)//2
                container[key]=make_value(cap)
                update(container,cap)
                candidate=copy.deepcopy(message)
                candidate["content"]=encode(candidate,envelope,wrapped)
                if fits(candidate):
                    low=cap;best=copy.deepcopy(envelope)
                else:high=cap-1
            # Re-decode after each growth to avoid stale nested object references.
            return best
        if name=="search_code":
            for index,hit in enumerate(full["data"]["matches"]):
                current=envelope["data"]["matches"][index]
                if current.get("anchor")!=hit.get("anchor"):return
                lines=hit["context"].split("\n")
                center=next((i for i,line in enumerate(lines) if line.startswith(hit["anchor"]+"|")),None)
                if center is None:continue
                def window(cap):
                    start=max(0,min(center-cap//2,len(lines)-cap))
                    return "\n".join(lines[start:start+cap])
                envelope=grow(current,"context",lines,window) or envelope
        elif name in {"code_intel","list_files"}:
            paths=[]
            def collect(value,path=()):
                if isinstance(value,dict):
                    for key,item in value.items():
                        if key in {"entries","files","symbols","matches"} and isinstance(item,list):paths.append((path,key,item))
                        if key!="history_projection":collect(item,path+(key,))
                elif isinstance(value,list):
                    for i,item in enumerate(value):collect(item,path+(i,))
            collect(full["data"])
            for path,key,items in paths:
                try:
                    current=envelope["data"]
                    for part in path:current=current[part]
                    if not isinstance(current.get(key),list):continue
                except (IndexError,KeyError,TypeError):continue
                def counts(container,cap):
                    meta=container.setdefault("history_projection",{})
                    meta.update(original_entry_count=len(items),returned_entry_count=cap,omitted_entries=len(items)-cap)
                    count={"files":"file_count","symbols":"symbol_count","matches":"match_count"}.get(key)
                    if count in container:container[count]=cap
                envelope=grow(current,key,items,lambda cap:copy.deepcopy(items[:cap]),counts) or envelope
        candidate=copy.deepcopy(message)
        candidate["content"]=encode(candidate,envelope,wrapped)
        if fits(candidate):message["content"]=candidate["content"]
    except (ValueError,KeyError,TypeError,AttributeError,IndexError):return
