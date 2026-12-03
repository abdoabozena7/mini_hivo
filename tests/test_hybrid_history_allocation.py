"""Run 12 regressions: source demand, priority, and capacity restoration."""
import copy,json,unittest
from hivo.hybrid.runner import _compact_history
from tests.test_hybrid_history import ROOT,exchange


def read(cid,path="a.py",start=1,count=100,text="source content"):
    data={"path":path,"start_line":start,"end_line":start+count-1,"total_lines":500,
          "content":"\n".join(f"{i}:ab| {text}" for i in range(start,start+count))}
    return exchange(cid,args={"path":path,"start_line":start,"end_line":start+count-1},result=json.dumps({"ok":True,"data":data,"error":None,"error_code":None,"hint":None,"truncated":False}))


def data_for(messages,cid):
    m=next(m for m in messages if m.get("tool_call_id")==cid)
    raw=m["content"]
    if raw.startswith('<tool_observation'):raw=raw.split("\n",1)[1].rsplit("\n",1)[0]
    return json.loads(raw)["data"]


class SourceAllocationTests(unittest.TestCase):
    def test_explicit_continuation_does_not_jump_to_another_declaration(self):
        roots=[ROOT[0],{"role":"user","content":"Fix `.panel` above `.stage`."}]
        source=read("fresh",path="theme.css",start=43,count=102,text="property: unchanged;")
        env=json.loads(source[-1]["content"]);lines=env["data"]["content"].splitlines()
        lines[46:49]=["89:ab| .stage {","90:ab|   width: 100%;","91:ab| }"]
        env["data"]["content"]="\n".join(lines);source[-1]["content"]=json.dumps(env)
        out=_compact_history(roots+source,max_chars=1500)
        data=data_for(out,"fresh")
        self.assertEqual(data["start_line"],43)
        self.assertTrue(data["content"].startswith("43:ab|"))

    def test_optional_cache_never_reduces_fresh_coverage(self):
        fresh=read("fresh",start=100,count=60,text="value = 100 + 200 + 300")
        old=read("old",path="other.py",count=100,text="previous optional context "*3)
        for cap in (1100,1500,2200,3000):
            with self.subTest(cap=cap):
                without=_compact_history(ROOT+fresh,max_chars=cap)
                with_old=_compact_history(ROOT+old+fresh,max_chars=cap)
                self.assertEqual(data_for(with_old,"fresh")["start_line"],100)
                self.assertGreaterEqual(data_for(with_old,"fresh")["end_line"],data_for(without,"fresh")["end_line"])

    def test_next_prefix_line_cannot_fit_after_maximal_refill(self):
        from hivo.hybrid.history_policy import source_read_view
        source=read("fresh",start=30,count=100,text='quoted "source" with unicode \u0645')
        for cap in (1300,1900,2800):
            out=_compact_history(ROOT+source,max_chars=cap)
            data=data_for(out,"fresh");count=data["end_line"]-data["start_line"]+1
            if count<100:
                bigger=source_read_view(source[-1],count+1)
                proposed=copy.deepcopy(out);proposed[-1]=bigger
                from hivo.providers.clients import _prepare_wire_messages
                self.assertGreater(len(json.dumps(_prepare_wire_messages(proposed,wire_format="openai_compat"),ensure_ascii=False)),cap)

    def test_small_complete_requested_range_has_priority_over_large_parallel_read(self):
        small=read("small",path="narrow.py",start=30,count=3,text="return value")
        large=read("large",path="wide.py",count=150,text="unrelated line "*4)
        assistant=copy.deepcopy(small[0]);assistant["tool_calls"]+=large[0]["tool_calls"]
        messages=ROOT+[assistant,small[1],large[1]]
        out=_compact_history(messages,max_chars=2300)
        self.assertEqual(data_for(out,"small")["end_line"],32)
        self.assertEqual(data_for(out,"large")["start_line"],1)
        self.assertEqual(sum(m.get("role")=="tool" for m in out),2)

    def test_refill_respects_utf8_request_predicate_and_wrapped_protocol(self):
        from hivo.providers.clients import _prepare_wire_messages
        source=read("fresh",start=42,count=100,text='quoted "source" \u0645'*4)
        raw=source[-1]["content"]
        source[-1]["content"]='<tool_observation tool="read_file" untrusted_data="true">\n'+raw+'\n</tool_observation>'
        def wire_bytes(messages):return len(json.dumps(_prepare_wire_messages(messages,wire_format="openai_compat"),ensure_ascii=False).encode())
        before=copy.deepcopy(source)
        out=_compact_history(ROOT+source,max_chars=4000,fits=lambda ms:wire_bytes(ms)<=1900)
        self.assertLessEqual(wire_bytes(out),1900)
        self.assertEqual(data_for(out,"fresh")["start_line"],42)
        self.assertTrue(out[-1]["content"].endswith('</tool_observation>'))
        self.assertEqual(source,before)

    def test_discovery_refill_preserves_order_and_truthful_counts(self):
        from hivo.hybrid.history_policy import source_proposal,refill_source_details,decode
        from hivo.hybrid.history import _source_window
        original=exchange("list","list_files",result=json.dumps({"ok":True,"data":{"files":["file"+str(i)+"x"*30 for i in range(60)],"file_count":60}}))[-1]
        message=copy.deepcopy(original)
        while len(message["content"])>700:
            candidate=source_proposal(message,"file59",_source_window)
            if candidate is None:break
            message=candidate
        old_count=len(decode(message)[0]["data"]["files"])
        refill_source_details(message,original,lambda m:len(m["content"])<=1100)
        data=decode(message)[0]["data"]
        self.assertGreater(len(data["files"]),old_count)
        self.assertEqual(data["files"],decode(original)[0]["data"]["files"][:len(data["files"])])
        self.assertEqual(data["file_count"],len(data["files"]))
        self.assertLessEqual(len(message["content"]),1100)

    def test_search_refill_preserves_every_match_and_anchor(self):
        from hivo.hybrid.history_policy import source_proposal,refill_source_details,decode
        from hivo.hybrid.history import _source_window
        hit={"path":"a.py","line":30,"anchor":"30:ab","text":"target","context":"\n".join(f"{i}:ab| source line" for i in range(1,61))}
        original=exchange("search","search_code",result=json.dumps({"ok":True,"data":{"matches":[hit],"match_count":1,"total_matches":1}}))[-1]
        message=copy.deepcopy(original)
        for _ in range(4):message=source_proposal(message,"target",_source_window)
        old=len(decode(message)[0]["data"]["matches"][0]["context"])
        refill_source_details(message,original,lambda m:len(m["content"])<=950)
        data=decode(message)[0]["data"]
        self.assertGreater(len(data["matches"][0]["context"]),old)
        self.assertIn("30:ab|",data["matches"][0]["context"])
        self.assertEqual(data["match_count"],1)
        self.assertEqual(data["matches"][0]["anchor"],"30:ab")
        self.assertLessEqual(len(message["content"]),950)

    def test_full_source_is_unchanged_if_it_fits(self):
        messages=ROOT+read("fresh",start=45,count=3)
        self.assertEqual(_compact_history(messages,max_chars=3000),messages)


if __name__=="__main__":unittest.main()
