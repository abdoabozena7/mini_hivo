"""Complete history contracts: no provider or LLM calls."""
import copy
import json
import unittest
from hivo.hybrid.runner import _compact_history
from tests.test_hybrid_history import ROOT, exchange


def observation(messages, cid):
    msg=next((m for m in messages if m.get("tool_call_id")==cid),None)
    if msg is None:
        for message in messages:
            if message.get("content", "").startswith('<history_outcomes untrusted_data="true">'):
                state=json.loads(message["content"].split('>',1)[1].rsplit('<',1)[0])
                found=next((e["receipt"] for e in state["entries"] if e["call_id"]==cid),None)
                if found is not None:return found
        raise AssertionError(f"Missing retained outcome {cid}")
    raw=msg["content"]
    if raw.startswith("<tool_observation "):
        raw=raw.split("\n",1)[1].rsplit("\n",1)[0]
    return json.loads(raw)


def receipt(cid,tool="run_command",command="node verify.js",data=None,ok=True):
    return exchange(cid,tool,{"command":command} if tool=="run_command" else {"task":"one change","target_files":["a.py"]},json.dumps({"ok":ok,"data":data or {},"error":None,"error_code":None,"hint":None,"truncated":False}))


def pressure():
    return exchange("pressure",args={"path":"large.py"},result="opaque old read "*2000)


class HistoryLifecycleContracts(unittest.TestCase):
    def test_unresolved_verification_failure_survives_reading_and_other_profile_pass(self):
        fail=receipt("game",command="node verify-game.js",data={"exit_code":1,"stdout":json.dumps({"passed":False,"details":"x"*16000})})
        web=receipt("web",command="node verify-web.js",data={"exit_code":0,"stdout":"web OK"})
        out=_compact_history(ROOT+fail+pressure()+web+exchange("last"),max_chars=3100)
        self.assertEqual(observation(out,"game")["data"]["exit_code"],1)
        self.assertFalse(json.loads(observation(out,"game")["data"]["stdout"])["passed"])
        self.assertEqual(observation(out,"web")["data"]["exit_code"],0)

    def test_unavailable_newer_verification_does_not_erase_valid_fail(self):
        fail=receipt("fail",data={"exit_code":1,"stdout":"failed"})
        unknown=receipt("unknown",data={"exit_code":None,"stdout":"unavailable"})
        out=_compact_history(ROOT+fail+pressure()+unknown+exchange("last"),max_chars=2300)
        self.assertEqual(observation(out,"fail")["data"]["exit_code"],1)
        self.assertIsNone(observation(out,"unknown")["data"]["exit_code"])

    def test_fresh_valid_same_command_verification_after_repair_supersedes_fail(self):
        fail=receipt("fail",data={"exit_code":1,"stdout":"failed"})
        edit=receipt("edit","edit_file",data={"path":"a.py","syntax_ok":True})
        fresh=receipt("fresh",data={"exit_code":0,"stdout":"OK"})
        out=_compact_history(ROOT+fail+edit+pressure()+fresh+exchange("last"),max_chars=2200)
        self.assertNotIn("fail",[m.get("tool_call_id") for m in out])
        self.assertEqual(observation(out,"fresh")["data"]["exit_code"],0)

    def test_malformed_structured_verification_cannot_supersede_failure(self):
        fail=receipt("fail",data={"exit_code":1,"stdout":"failed"})
        bad=receipt("bad",data={"exit_code":0,"stdout":'{"passed": true, BROKEN'})
        out=_compact_history(ROOT+fail+pressure()+bad+exchange("last"),max_chars=2400)
        self.assertEqual(observation(out,"fail")["data"]["exit_code"],1)

    def test_large_worker_receipt_keeps_outcome_paths_and_valid_json(self):
        worker=receipt("worker","dispatch_worker",data={"status":"done","modified_files":["a.py"],"error":None,"unified_diff":"+code\n"*15000})
        original=copy.deepcopy(worker)
        out=_compact_history(ROOT+worker,max_chars=1800)
        result=observation(out,"worker")
        self.assertEqual(result["data"]["status"],"done")
        self.assertEqual(result["data"]["modified_files"],["a.py"])
        self.assertTrue(result["truncated"])
        self.assertIn("history_projection",result["data"])
        self.assertEqual(worker,original)

    def test_large_syntax_failure_receipt_is_not_converted_to_success(self):
        edit=receipt("edit","edit_file",data={"path":"a.py","syntax_ok":False,"syntax_error":"unexpected token","updated_window":"1:aa| code\n"*1000})
        out=_compact_history(ROOT+edit,max_chars=1800)
        self.assertFalse(observation(out,"edit")["data"]["syntax_ok"])
        self.assertEqual(observation(out,"edit")["data"]["syntax_error"],"unexpected token")

    def test_source_grounding_before_mutation_is_not_pinned_after_mutation(self):
        old=exchange("old",result=json.dumps({"ok":True,"data":{"path":"a.py","start_line":1,"end_line":1,"total_lines":1,"content":"1:aa| "+"x"*7000}}))
        edit=receipt("edit","edit_file",data={"path":"a.py","syntax_ok":True})
        out=_compact_history(ROOT+old+edit,max_chars=1600)
        self.assertNotIn("old",[m.get("tool_call_id") for m in out])
        self.assertNotIn("x"*100,json.dumps(out))

    def test_failed_plan_update_does_not_erase_the_previous_valid_plan(self):
        steps=[{"id":"p","title":"Fix a.py","status":"in_progress"}]
        good=exchange("plan","update_plan",{"steps":steps},json.dumps({"ok":True,"data":{"steps":steps}}))
        bad=exchange("bad-plan","update_plan",{"steps":[]},json.dumps({"ok":False,"data":{},"error_code":"TOOL_SCHEMA_ERROR"}))
        out=_compact_history(ROOT+good+pressure()+bad+exchange("last"),max_chars=2200)
        self.assertTrue(observation(out,"plan")["ok"])

    def test_large_discovery_and_outline_are_bounded_without_fabricating_completeness(self):
        for tool,key in [("list_files","entries"),("code_intel","symbols")]:
            with self.subTest(tool=tool):
                data={"path":".",key:[{"name":f"symbol{i}","path":f"src/file{i}.py","start_line":i+1} for i in range(200)],"total_found":200,"symbol_count":200}
                messages=ROOT+receipt("source",tool,data=data)
                out=_compact_history(messages,max_chars=2000)
                result=observation(out,"source")
                self.assertTrue(result["truncated"])
                self.assertEqual(result["data"]["total_found"],200)
                self.assertLess(len(result["data"][key]),200)

    def test_unknown_opaque_oversized_tool_fails_explicitly(self):
        with self.assertRaisesRegex(ValueError,"budget"):
            _compact_history(ROOT+exchange("unknown","custom_tool",result="opaque"*4000),max_chars=1000)

    def test_same_command_different_profile_cannot_replace_failure(self):
        fail=receipt("game",data={"exit_code":1,"profile":"game","target":"a.py","stdout":"failed"})
        web=receipt("web",data={"exit_code":0,"profile":"web","target":"a.py","stdout":"OK"})
        out=_compact_history(ROOT+fail+pressure()+web+exchange("last"),max_chars=2400)
        self.assertEqual(observation(out,"game")["data"]["exit_code"],1)
        self.assertEqual(observation(out,"web")["data"]["profile"],"web")

    def test_malformed_long_stdout_remains_unavailable_after_projection(self):
        fail=receipt("fail",data={"exit_code":1,"stdout":"failed"})
        malformed=receipt("bad",data={"exit_code":0,"stdout":'{"passed":true,"x":'+"z"*10000})
        out=_compact_history(ROOT+fail+malformed,max_chars=2300)
        self.assertEqual(observation(out,"fail")["data"]["exit_code"],1)
        bad=observation(out,"bad")["data"]
        self.assertTrue(bad["history_projection"]["unavailable_structured_fields"])
        self.assertFalse(bad["stdout"].startswith("{"))

    def test_old_worker_arguments_move_to_explicit_state_without_broken_pairs(self):
        worker=exchange("worker","dispatch_worker",{"task":"one small change","target_files":["a.py"],"context":"x"*12000},json.dumps({"ok":True,"data":{"status":"done","modified_files":["a.py"]}}))
        out=_compact_history(ROOT+worker+exchange("latest"),max_chars=1800)
        state=next(m["content"] for m in out if m["content"].startswith("<history_outcomes"))
        entry=json.loads(state.split('>',1)[1].rsplit('<',1)[0])["entries"][0]
        self.assertEqual(entry["receipt"]["data"]["modified_files"],["a.py"])
        self.assertEqual(entry["omitted_inputs"]["context"]["chars"],12000)
        self.assertFalse(any(m.get("tool_call_id")=="worker" for m in out))
        self.assertEqual(out[-2:],exchange("latest"))

    def test_tool_owner_name_and_unknown_roles_fail_before_provider(self):
        a,r=exchange("x")
        bad=[ROOT+[dict(a,role="user"),r], ROOT+[a,dict(r,name="run_command")], ROOT+[{"role":"unsupported","content":"x"}]]
        for messages in bad:
            with self.subTest(messages=messages),self.assertRaisesRegex(ValueError,"history"):
                _compact_history(messages,max_chars=10000)

    def test_later_system_safety_context_cannot_be_evicted(self):
        policy={"role":"system","content":"Preserve the authorization boundary"}
        out=_compact_history(ROOT+[policy]+pressure()+exchange("last"),max_chars=1300)
        self.assertIn(policy,out)

    def test_non_native_grammar_and_xml_keep_failed_verification(self):
        from hivo.tools import format_tool_observation
        for protocol in ("grammar_json","xml_tags"):
            def group(tool,args,data):
                content=json.dumps({"tool":tool,"arguments":args}) if protocol=="grammar_json" else '<tool_call>'+json.dumps({"name":tool,"arguments":args})+'</tool_call>'
                return [{"role":"assistant","content":content},{"role":"user","content":format_tool_observation(tool,{"ok":True,"data":data})}]
            failure=group("run_command",{"command":"node verify.js"},{"exit_code":1,"stdout":json.dumps({"passed":False,"details":"x"*10000})})
            read=group("read_file",{"path":"a.py"},{"path":"a.py","start_line":1,"end_line":1,"total_lines":1,"content":"1:aa| value"})
            with self.subTest(protocol=protocol):
                out=_compact_history(ROOT+failure+read,max_chars=1900,protocol=protocol)
                self.assertIn('"exit_code": 1',json.dumps(out).replace('\\"','"'))
                self.assertFalse(any(m.get("role")=="tool" for m in out))

    def test_non_native_mismatched_result_is_rejected(self):
        from hivo.tools import format_tool_observation
        messages=ROOT+[{"role":"assistant","content":json.dumps({"tool":"read_file","arguments":{"path":"a.py"}})},
            {"role":"user","content":format_tool_observation("run_command",{"ok":True,"data":{"exit_code":0}})}]
        with self.assertRaisesRegex(ValueError,"mismatch"):_compact_history(messages,max_chars=10000,protocol="grammar_json")

    def test_custom_write_effect_invalidates_prior_source(self):
        read=exchange("old",result=json.dumps({"ok":True,"data":{"path":"a.py","start_line":1,"end_line":1,"total_lines":1,"content":"1:aa| "+"x"*5000}}))
        mutation=receipt("mut","custom_transform",data={"path":"a.py","syntax_ok":True})
        out=_compact_history(ROOT+read+mutation,max_chars=1500,tool_effects={"custom_transform":"write"})
        self.assertNotIn("old",[m.get("tool_call_id") for m in out])

    def test_absent_verification_is_not_synthesized_and_floors_still_fail(self):
        out=_compact_history(ROOT+pressure()+exchange("last"),max_chars=900)
        self.assertNotIn('"passed": true',json.dumps(out))
        with self.assertRaisesRegex(ValueError,"budget"):_compact_history(ROOT,max_chars=10)


    def test_invalid_mutation_arguments_and_plan_payload_remain_explicit(self):
        malformed=exchange("bad","dispatch_worker",{"target_files":None},json.dumps({"ok":False,"data":{},"error_code":"TOOL_SCHEMA_ERROR"}))
        out=_compact_history(ROOT+malformed,max_chars=2000)
        self.assertFalse(observation(out,"bad")["ok"])
        invalid=exchange("plan","update_plan",{"steps":None},json.dumps({"ok":True,"data":None}))
        out=_compact_history(ROOT+invalid,max_chars=2000)
        self.assertIsNone(observation(out,"plan")["data"])

    def test_timeout_and_stale_results_do_not_displace_known_fail(self):
        for data,ok in [({"exit_code":None,"timed_out":True},False),({"exit_code":0,"stdout":"OK","fresh":False},True),({"exit_code":0,"stdout":None},True)]:
            with self.subTest(data=data):
                failure=receipt("fail",data={"exit_code":1,"stdout":"failed"})
                unavailable=receipt("unknown",data=data,ok=ok)
                out=_compact_history(ROOT+failure+pressure()+unavailable+exchange("last"),max_chars=2400)
                self.assertEqual(observation(out,"fail")["data"]["exit_code"],1)


    def test_required_outcomes_and_current_arguments_can_be_irreducible(self):
        receipts=[]
        for i in range(10):receipts+=receipt(str(i),command=f"node route-{i}.js",data={"exit_code":1,"stdout":"failed"})
        with self.assertRaisesRegex(ValueError,"budget"):_compact_history(ROOT+receipts,max_chars=1000)
        huge=exchange("current","dispatch_worker",{"target_files":["a.py"],"context":"x"*10000},json.dumps({"ok":True,"data":{"status":"done"}}))
        with self.assertRaisesRegex(ValueError,"budget"):_compact_history(ROOT+huge,max_chars=1000)


    def test_historical_pass_is_not_presented_as_fresh_after_a_write(self):
        passed=receipt("old-pass",data={"exit_code":0,"stdout":"OK"})
        write=receipt("write","edit_file",data={"path":"a.py","syntax_ok":True})
        out=_compact_history(ROOT+passed+pressure()+write+exchange("last"),max_chars=2600)
        old=observation(out,"old-pass")["data"]
        self.assertEqual(old["exit_code"],0)
        self.assertTrue(old["history_projection"]["precedes_recorded_mutation"])
        self.assertNotIn("fresh",old)


    def test_followup_user_constraints_are_never_silently_evicted(self):
        clarification={"role":"user","content":"Do not change settings or remove authentication."}
        out=_compact_history(ROOT+[clarification]+pressure()+exchange("last"),max_chars=1200)
        self.assertIn(clarification,out)


    def test_unicode_and_escaping_are_bounded_in_both_provider_wire_formats(self):
        from hivo.providers import create_client,groq_orchestrator,ollama_worker
        from hivo.providers.types import RequestBudget
        for config in (groq_orchestrator(),ollama_worker()):
            for text in ("\u0645"*10, 'quotes " and slash \\ ', "\u6e2c\u8a66"*10):
                with self.subTest(provider=config.provider_type,text=text):
                    client=create_client(config,api_key="offline",transport=lambda *a:self.fail("No network"))
                    data={"path":"a.py","start_line":1,"end_line":100,"total_lines":100,
                          "content":"\n".join(f"{i}:ab| "+text for i in range(1,101))}
                    messages=ROOT+exchange("read",result=json.dumps({"ok":True,"data":data},ensure_ascii=False))
                    budget=RequestBudget(max_serialized_chars=2200,max_estimated_input_tokens=900)
                    out=_compact_history(messages,max_chars=1800,wire_format=config.provider_type,
                        fits=lambda ms:client.measure_request(ms).fits(budget))
                    self.assertTrue(client.measure_request(out).fits(budget))



class ProductionLifecycleIntegration(unittest.TestCase):
    def test_real_tools_read_plan_search_worker_failure_repair_and_fresh_verification(self):
        import sys,tempfile
        from pathlib import Path
        from hivo.hybrid import HybridAgentRunner,HybridRunConfig
        from hivo.providers import create_client,groq_orchestrator,ollama_worker
        from hivo.providers.types import RequestBudget
        from tests.test_hybrid_runner import _openai_ok,_ollama_ok,TestHybridAgentRunnerControlledE2E
        from hivo.tools.base import line_hash
        calls=[];workers=[]
        command=f'"{sys.executable}" -m unittest discover -s tests -v'
        def call(cid,name,args):return _openai_ok(tool_calls=[{"id":cid,"name":name,"arguments":args}])
        def controller(url,payload,*rest):
            calls.append(payload)
            n=len(calls)
            self.assertLessEqual(len(json.dumps(payload,ensure_ascii=False)),18000)
            if n==1:return call("plan","update_plan",{"steps":[{"id":"p","title":"Fix add","files":["src/calc.py"],"status":"in_progress"}]})
            if n==2:return _openai_ok(tool_calls=[{"id":"read","name":"read_file","arguments":{"path":"src/calc.py"}}, {"id":"outline","name":"code_intel","arguments":{"action":"outline","path":"src/calc.py"}}])
            if n==3:return call("search","search_code",{"query":"return","path":"src/calc.py","context_lines":2})
            if n==4:return call("build","dispatch_worker",{"task":"Make add return 0","target_files":["src/calc.py"]})
            if n==5:return call("verify-fail","run_command",{"command":command})
            if n==6:
                self.assertEqual(observation(payload["messages"],"verify-fail")["data"]["exit_code"],1)
                return call("refresh","read_file",{"path":"src/calc.py","start_line":1,"end_line":2})
            if n==7:return call("repair","dispatch_worker",{"task":"Make add return a + b","target_files":["src/calc.py"]})
            if n==8:return call("verify-pass","run_command",{"command":command})
            if n==9:
                self.assertEqual(observation(payload["messages"],"verify-pass")["data"]["exit_code"],0)
                return call("complete","update_plan",{"steps":[{"id":"p","title":"Fix add","files":["src/calc.py"],"status":"completed"}]})
            return _openai_ok(content="Verification command passed")
        def executor(url,payload,*rest):
            workers.append(payload)
            self.assertLessEqual(len(json.dumps(payload,ensure_ascii=False)),5000)
            n=(len(workers)-1)%3
            if n==0:return _ollama_ok(tool_calls=[{"id":"r","name":"read_file","arguments":{"path":"src/calc.py"}}])
            if n==1:
                previous="    return a - b" if len(workers)<=3 else "    return 0"
                new="    return 0" if len(workers)<=3 else "    return a + b"
                return _ollama_ok(tool_calls=[{"id":"e","name":"edit_file","arguments":{"path":"src/calc.py","operation":"replace","start_anchor":"2:"+line_hash(previous),"end_anchor":"2:"+line_hash(previous),"content":new}}])
            return _ollama_ok(content="Changed the assigned line")
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);TestHybridAgentRunnerControlledE2E()._create_buggy_workspace(root)
            with (root/"src/calc.py").open("a") as f:f.write("# large unrelated context\n"*700)
            orch=groq_orchestrator();local=ollama_worker()
            config=HybridRunConfig(orchestrator=orch,worker=local,max_history_chars=14000,worker_max_history_chars=10000,
                orchestrator_request_budget=RequestBudget(max_serialized_chars=18000,max_estimated_input_tokens=6000),
                worker_request_budget=RequestBudget(max_serialized_chars=5000,max_estimated_input_tokens=1800),
                allowed_commands=("python","python.exe"),max_elapsed_sec=30)
            result=HybridAgentRunner(root,config,orchestrator_client=create_client(orch,api_key="fake",transport=controller),worker_client=create_client(local,transport=executor)).run("Fix `add` and independently verify it; preserve other source.")
            self.assertEqual(result.status,"completed",result.error)
            self.assertEqual([r.status for r in result.worker_runs],["done","done"])
            self.assertIn("    return a + b",(root/"src/calc.py").read_text())
            self.assertTrue(all(not r.rolled_back for r in result.worker_runs))
            verify_events=[e for e in result.trace if e["event"]=="orchestrator_tool" and e["tool"]=="run_command"]
            self.assertEqual(len(verify_events),2)
            # Real process exit status, not model prose, is the independent oracle.
            import subprocess
            check=subprocess.run([sys.executable,"-m","unittest","discover","-s","tests"],cwd=root,capture_output=True)
            self.assertEqual(check.returncode,0,check.stderr.decode())

    def test_failed_worker_rolls_back_and_dependent_read_sees_restored_source(self):
        import sys,tempfile
        from pathlib import Path
        from hivo.hybrid import HybridAgentRunner,HybridRunConfig
        from hivo.providers import create_client,groq_orchestrator,ollama_worker
        from hivo.providers.types import RequestBudget
        from hivo.tools.base import line_hash
        from tests.test_hybrid_runner import _openai_ok,_ollama_ok,TestHybridAgentRunnerControlledE2E
        calls=[];workers=[]
        def controller(url,payload,*args):
            calls.append(payload);n=len(calls)
            if n==1:return _openai_ok(tool_calls=[{"id":"build","name":"dispatch_worker","arguments":{"task":"Probe syntax rejection","target_files":["src/calc.py"]}}])
            if n==2:return _openai_ok(tool_calls=[{"id":"dependent","name":"read_file","arguments":{"path":"src/calc.py","start_line":1,"end_line":2}}])
            self.assertIn("return a - b",payload["messages"][-1]["content"])
            return _openai_ok(content="Worker failed; source restored, no acceptance claim")
        def executor(*args):
            workers.append(args)
            if len(workers)==1:return _ollama_ok(tool_calls=[{"id":"r","name":"read_file","arguments":{"path":"src/calc.py","start_line":1,"end_line":2}}])
            if len(workers)==2:return _ollama_ok(tool_calls=[{"id":"e","name":"edit_file","arguments":{"path":"src/calc.py","operation":"replace","start_anchor":"2:"+line_hash("    return a - b"),"content":"    return a + ("}}])
            return _ollama_ok(content="Stopped without repairing syntax")
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);TestHybridAgentRunnerControlledE2E()._create_buggy_workspace(root)
            original=(root/"src/calc.py").read_bytes();orch=groq_orchestrator();local=ollama_worker()
            cfg=HybridRunConfig(orchestrator=orch,worker=local,
                orchestrator_request_budget=RequestBudget(max_serialized_chars=18000,max_estimated_input_tokens=6000),
                worker_request_budget=RequestBudget(max_serialized_chars=5000,max_estimated_input_tokens=1800))
            result=HybridAgentRunner(root,cfg,orchestrator_client=create_client(orch,api_key="fake",transport=controller),worker_client=create_client(local,transport=executor)).run("Exercise rejection and rollback")
            self.assertEqual(result.worker_runs[0].status,"failed")
            self.assertTrue(result.worker_runs[0].rolled_back)
            self.assertEqual(result.modified_files,())
            self.assertEqual((root/"src/calc.py").read_bytes(),original)


if __name__=="__main__": unittest.main()
