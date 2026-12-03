"""Quarter-point bands, trend scoring and consistent top-ten selection."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
from dhan_visual.ce_ranking import CE, ATM, ce_rank_key, rank_ce, trend_score
from dhan_visual.mobile_cards import sort_ce5_rows
from dhan_visual.mobile_refresh_policy import leaders, top_symbols


def stock(symbol, premium, score=0, atm=0):
    r = {"Stock":symbol, CE:premium, ATM:atm, "CMP (₹)":100}
    for i, col in enumerate(("Monthly R1","EMA 20","EMA 10","EMA 50","EMA 200")):
        r[col] = 90 if i < score else 110
    return r


class PremiumBandTests(unittest.TestCase):
    def test_user_examples_and_strict_boundaries(self):
        rows = [stock("A",4,0),stock("B",3.9,5),stock("C",3.75,5),
                stock("D",3.8,1),stock("E",4.01,0),stock("F",3.7,0)]
        self.assertEqual([r["Stock"] for r in rank_ce(rows)],list("EBDACF"))
        self.assertEqual([r["Stock"] for r in rank_ce([stock("A",3.25,1),stock("B",3.22,5)])],["B","A"])
        self.assertEqual([r["Stock"] for r in rank_ce([stock("A",3.8,0),stock("B",3.7,5)])],["A","B"])

    def test_equal_score_falls_back_to_actual_premium_then_symbol(self):
        rows = [stock("Z",3.9,2),stock("B",4,2),stock("A",4,2),stock("L",3.89,2)]
        self.assertEqual([r["Stock"] for r in rank_ce(rows)],["A","B","Z","L"])
        self.assertEqual(sort_ce5_rows(pd.DataFrame(rows))["Stock"].tolist(),["A","B","Z","L"])

    def test_missing_invalid_and_equal_indicators_do_not_score(self):
        row = {"Stock":"A",CE:3.9,"CMP (₹)":100,"EMA 20":100,"EMA 10":None,
               "EMA 50":float("nan"),"EMA 200":0,"Monthly R1":110,"> R1":"✅ Yes"}
        self.assertEqual(trend_score(row),0)
        self.assertEqual(trend_score({"Stock":"B","> R1":"✅ Yes"}),1)
        self.assertEqual(trend_score({"Stock":"C","> R1":pd.NA}),0)
        rows = [stock("Z",None,5),stock("B",float("inf"),5),stock("A",0,0)]
        self.assertEqual([r["Stock"] for r in rank_ce(rows)],["A","B","Z"])

    def test_ce_top_ten_matches_cards_but_straddle_remains_independent(self):
        rows = [stock(f"S{i:02}",4-i*.01,i%6,i) for i in range(15)]
        ce = leaders(rows, CE)
        self.assertEqual([r["Stock"] for r in ce],sort_ce5_rows(pd.DataFrame(rows))["Stock"].tolist()[:10])
        self.assertEqual([r["Stock"] for r in leaders(rows,ATM)],[f"S{i:02}" for i in range(14,4,-1)])
        self.assertEqual(set(top_symbols(rows)),{r["Stock"] for r in ce+leaders(rows,ATM)})

    def test_payload_ranks_after_attaching_indicators(self):
        from dhan_visual.mobile_refresh_ui import payload_for
        from dhan_visual.selective_scan import new_snapshot
        snap=new_snapshot("key","DEC-26",7,0)
        snap.update(complete=True,completed_at="2026-11-30T10:00:00+05:30")
        snap["levels"]={"B":SimpleNamespace(ema200=90,ema50=90,ema20=90,ema10=90,monthly_r1=90)}
        frame=pd.DataFrame([{"Stock":"A",CE:4,"CMP (₹)":100},{"Stock":"B",CE:3.9,"CMP (₹)":100}])
        payload=payload_for(snap,frame)
        self.assertEqual([r["Stock"] for r in payload["rows"]],["B","A"])

    @unittest.skipUnless(shutil.which("node"),"Node.js unavailable")
    def test_v3_rank_matches_python_on_saved_numeric_quotes(self):
        path=Path(__file__).resolve().parents[1]/"dhan_visual"/"mobile_v3_assets"/"app.js"
        source=path.read_text(encoding="utf-8")
        helpers=source[source.index('const CE='):source.index('let rankedFor=')]
        rows=[stock("A",4,0),stock("B",3.9,5),stock("C",3.75,5),stock("D",4.01,0),
              {"Stock":"X",CE:None}, {"Stock":"Y",CE:3.95,"CMP (₹)":100,"> R1":"✅ Yes"}]
        code=helpers+"\nconst test="+json.dumps(rows)+";console.log(JSON.stringify({order:test.sort(ceOrder).map(r=>r.Stock),max:maxCE(test)}));"
        result=json.loads(subprocess.check_output(["node","-e",code],text=True))
        self.assertEqual(result["order"],[r["Stock"] for r in rank_ce(rows)])
        self.assertEqual(result["max"],4.01)


if __name__=="__main__":
    unittest.main()
