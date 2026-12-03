"""Protocol-aware bounded history projection. No model-generated summaries."""
import copy
import json
import re

from .history_policy import SOURCE_TOOLS, MUTATION_TOOLS, retention, mission_for, project_receipt, ledger_entries, observation_tool, source_proposal, annotate_prior_verification, content_cost, source_read_view, refill_source_details


class HistoryBudgetExceeded(ValueError):
    """An irreducible view, with a private projection for numeric diagnostics."""
    def __init__(self, message, projected_messages):
        super().__init__(message)
        self.projected_messages = projected_messages


def _read_envelope(message):
    from .history_policy import decode
    return decode(message)


def _source_window(lines, mission, cap):
    """Select an exact source interval; lexical relevance never grants authority."""
    candidates = []
    code = [line.split("|", 1)[-1].lstrip() for line in lines]
    for index, line in enumerate(code):
        match = re.match(r"(?:(?:export|default|async)\s+)*(?:function|def|class)\s+([\w$]+)", line)
        selector = re.match(r"([.#][\w.-]+)[^{}]*\{", line)
        name = match.group(1) if match else selector.group(1) if selector else None
        if name:
            mention = re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", mission)
            if mention:
                candidates.append((mention.start(), index))
    start = min(candidates)[1] if candidates else 0
    # Prefer the full declaration block if it is already in the observed range
    # and fits; otherwise deliver an explicitly partial anchored interval.
    end = min(len(lines), start + max(1, cap))
    if candidates:
        from hivo.tools.code_intel import _find_brace_block_end
        block_end = _find_brace_block_end(code, start)
        if start + 1 < block_end <= end:
            end = block_end
    return lines[start:end], start


def compact_history(messages, *, max_chars, keep_recent=4, protocol="native", fits=None, wire_format="openai_compat", tool_effects=None):
    from hivo.providers.clients import _prepare_wire_messages
    history = copy.deepcopy(messages)
    if any(not isinstance(m,dict) or m.get("role") not in {"system","developer","user","assistant","tool"} for m in history):
        raise ValueError("Invalid history: unsupported message structure/role")
    mission = str(history[1].get("content", "")) if len(history) > 1 else ""
    groups = []
    i = 2
    while i < len(history):
        message = history[i]
        if message.get("role") == "tool":
            raise ValueError("Invalid history: orphan tool result")
        group = [message]
        calls = message.get("tool_calls") or []
        i += 1
        if calls:
            if message.get("role") != "assistant":
                raise ValueError("Invalid history: only assistant messages may own tool calls")
            if not isinstance(calls, list) or any(not isinstance(call, dict) for call in calls):
                raise ValueError("Invalid history: malformed tool calls")
            if any(not isinstance(call.get("function"), dict) for call in calls):
                raise ValueError("Invalid history: malformed tool function")
            if any(not isinstance(call["function"].get("name"),str) or not call["function"]["name"] for call in calls):
                raise ValueError("Invalid history: missing tool function name")
            names_by_id = {call.get("id"):call["function"]["name"] for call in calls if isinstance(call.get("id"),str)}
            ids = [call.get("id") for call in calls]
            if any(not isinstance(cid, str) or not cid for cid in ids) or len(set(ids)) != len(ids):
                raise ValueError("Invalid history: missing or duplicate tool call ID")
            remaining = set(ids)
            while i < len(history) and history[i].get("role") == "tool":
                result = history[i]
                if result.get("tool_call_id") not in remaining:
                    raise ValueError("Invalid history: mismatched or duplicate tool result")
                if result.get("name") and result["name"] != names_by_id[result["tool_call_id"]]:
                    raise ValueError("Invalid history: tool result name does not match its call")
                remaining.remove(result["tool_call_id"])
                group.append(result)
                i += 1
            if remaining:
                raise ValueError("Invalid history: missing tool result")
        elif protocol != "native" and message.get("role") == "assistant":
            while i < len(history) and history[i].get("role") == "user":
                group.append(history[i])
                i += 1
        groups.append(group)
    if any(m.get("tool_calls") or m.get("role") == "tool" for m in history[:2]):
        raise ValueError("Invalid history: tool exchange in protected root")
    original_groups = copy.deepcopy(groups)
    protected, mutation_cutoff, _ = retention(groups, tool_effects)
    mission = mission_for(groups, mission)
    retained = set(range(len(groups)))
    note = []
    optional_note = []
    ledger = []
    note_prefix = '<history_read_inventory untrusted_data="true">'
    existing_note = next((j for j,g in enumerate(groups)
                          if g[0].get("content", "").startswith(note_prefix)), None)
    if existing_note is not None:
        optional_note=copy.deepcopy(groups[existing_note])
        retained.discard(existing_note)
        protected.discard(existing_note)
    def project():
        return history[:2] + ledger + note + [m for j, g in enumerate(groups) if j in retained for m in g]
    def acceptable(out):
        count = len(json.dumps(_prepare_wire_messages(out, wire_format=wire_format), ensure_ascii=False))
        return (max_chars <= 0 or count <= max_chars) and (fits is None or fits(out))
    out = project()
    if not acceptable(out):
        annotate_prior_verification(groups, tool_effects)
        out = project()
    if not acceptable(out) and existing_note is None:
        inventory = {}
        for message in history[2:]:
            if observation_tool(message) != "read_file":
                continue
            try:
                raw = message.get("content", "")
                if raw.startswith('<tool_observation tool="read_file" untrusted_data="true">\n'):
                    raw = raw.split("\n", 1)[1].rsplit("\n", 1)[0]
                envelope = json.loads(raw)
                data = envelope["data"]
                if envelope.get("ok") is True and isinstance(data.get("path"), str):
                    inventory.setdefault(data["path"], []).append([data["start_line"], data["end_line"]])
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        if inventory:
            # Bounded receipt inventory, never a claim that all source was sent
            # to the model or that previously read anchors are still current.
            compact = {p: spans[-4:] for p, spans in list(inventory.items())[-6:]}
            # Preserve actual task-referenced source from evictable read groups.
            # Invalidate all older excerpts after any mutation/dispatch attempt:
            # this is conservative across success, rollback and unknown outcome.
            cutoff = mutation_cutoff
            excerpts = []
            for j in range(len(groups) - 1, cutoff, -1):
                if j in protected:
                    continue
                for message in groups[j]:
                    if observation_tool(message) != "read_file":
                        continue
                    try:
                        envelope, _ = _read_envelope(message)
                        data = envelope["data"]
                        if envelope.get("ok") is not True:
                            continue
                        lines = data["content"].split("\n")
                        cap = 12
                        selected, offset = _source_window(lines, mission, cap)
                        while cap > 1 and len("\n".join(selected)) > 320:
                            cap = max(1, cap//2)
                            selected, offset = _source_window(lines, mission, cap)
                        excerpt = {"path": data["path"], "content": "\n".join(selected)}
                        if len(json.dumps(excerpts + [excerpt], ensure_ascii=False)) <= 1200:
                            excerpts.append(excerpt)
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
            if excerpts:
                compact = {"tool_read_ranges": compact, "source_excerpts": excerpts}
            payload = json.dumps(compact, ensure_ascii=False).replace("</history_read_inventory>", "<\\/history_read_inventory>")
            if len(payload) <= 2000:
                optional_note = [{"role": "user", "content": note_prefix +
                    "Tool-read ranges and explicitly retained source_excerpts only; other content is NOT retained here. "
                    "This is not proof of understanding or verification. Old anchors may be stale after writes. " +
                    payload + "</history_read_inventory>"}]
                out = project()
    for index in range(len(groups)):
        if acceptable(out):
            break
        if index not in protected:
            retained.discard(index)
            out = project()
    if not acceptable(out):
        for message in out:
            if observation_tool(message) is not None and observation_tool(message) not in SOURCE_TOOLS | {"update_plan"}:
                project_receipt(message)
    # Normalize older non-source state before sacrificing fresh source. Keep
    # the newest protocol exchange native and transfer only validated outcomes.
    if not acceptable(out):
        transferable={j for j in retained if j!=len(groups)-1
            and not any(observation_tool(m) in SOURCE_TOOLS for m in groups[j])
            and ledger_entries(groups,{j},original_groups) is not None}
        entries=ledger_entries(groups,transferable,original_groups)
        if entries:
            payload=json.dumps({"entries":entries},ensure_ascii=False).replace("</history_outcomes>","<\\/history_outcomes>")
            candidate_ledger=[{"role":"user","content":'<history_outcomes untrusted_data="true">'+payload+'</history_outcomes>'}]
            old_ledger=ledger;old_retained=retained.copy()
            before=content_cost(json.dumps(out,ensure_ascii=False))
            ledger=candidate_ledger;retained.difference_update(transferable)
            candidate=project();after=content_cost(json.dumps(candidate,ensure_ascii=False))
            if after[0]<=before[0] and after[1]<before[1]:out=candidate
            else:ledger=old_ledger;retained=old_retained
    # Superseded pre-mutation source is never a mandatory grounding floor.
    # One global, monotone allocator for all source tools. Candidates must be
    # valid structured views and must reduce serialized size; no growing hints
    # or tool-by-tool emergency fallbacks can create another hidden floor.
    while not acceptable(out):
        proposals=[]
        for message in out:
            if observation_tool(message) in SOURCE_TOOLS:
                proposal=source_proposal(message,mission,_source_window)
                if proposal is not None:
                    before,after=content_cost(message["content"]),content_cost(proposal["content"])
                    proposals.append((before[1]-after[1],message,proposal))
        if proposals:
            _,message,proposal=max(proposals,key=lambda item:item[0])
            message["content"]=proposal["content"]
            continue
        if note:
            note.clear();out=project();continue
        break
    if not acceptable(out):
        transferable = {j for j in retained if j != len(groups)-1
                        and ledger_entries(groups,{j},original_groups) is not None}
        entries = ledger_entries(groups, transferable, original_groups)
        if entries:
            payload = json.dumps({"entries":entries}, ensure_ascii=False).replace("</history_outcomes>", "<\\/history_outcomes>")
            ledger = ledger + [{"role":"user", "content":'<history_outcomes untrusted_data="true">' + payload + '</history_outcomes>'}]
            retained.difference_update(transferable)
            note.clear()
            out = project()
    if not acceptable(out):
        count = len(json.dumps(_prepare_wire_messages(out, wire_format=wire_format), ensure_ascii=False))
        raise HistoryBudgetExceeded(f"History budget exceeded: irreducible semantic/protocol floor; message_chars={count}, max_chars={max_chars}, protected_exchanges={len(retained)}",out)
    # Restore from original observations, not already-reduced views. Short ranges
    # get first refusal; every candidate is measured against the final request.
    originals={id(groups[j][k]): original_groups[j][k]
               for j in retained for k in range(len(groups[j]))}
    sources=[m for m in out if observation_tool(m) in SOURCE_TOOLS and id(m) in originals]
    sources.sort(key=lambda m:content_cost(originals[id(m)].get("content",""))[1])
    for message in sources:
        original=originals[id(message)]
        saved=message["content"]
        message["content"]=original["content"]
        if acceptable(out):continue
        message["content"]=saved
        if observation_tool(message)!="read_file":
            def fits_detail(candidate):
                previous=message["content"]
                message["content"]=candidate["content"]
                try:return acceptable(out)
                finally:message["content"]=previous
            refill_source_details(message,original,fits_detail)
            continue
        try:
            envelope,_=_read_envelope(original)
            total=len(envelope["data"]["content"].split("\n"))
            current,_=_read_envelope(message)
            low=len(current["data"]["content"].split("\n"));high=total-1
            while low<high:
                mid=(low+high+1)//2
                view=source_read_view(original,mid)
                if view is None:break
                message["content"]=view["content"]
                if acceptable(out):low=mid;saved=message["content"]
                else:high=mid-1
            message["content"]=saved
        except (ValueError,KeyError,TypeError,AttributeError):
            message["content"]=saved
    # Cached historical context is optional and cannot displace fresh source.
    if optional_note:
        note[:]=optional_note
        candidate=project()
        if acceptable(candidate):out=candidate
        else:note.clear()
    return out
