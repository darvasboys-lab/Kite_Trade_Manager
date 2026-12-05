"""Regression coverage for the daily full/leader-only refresh contract."""
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from dhan_visual.mobile_refresh_policy import CE, ATM, leaders, top_symbols, refresh_targets, merge_refresh
from dhan_visual.workspace_store import validate

FILTERS = dict(expiry="DEC-26", maximum=7, minimum=0, r1_filter="Include all stocks")
MORNING = "2026-11-30T09:15:00+05:30"
AFTERNOON = "2026-11-30T13:30:00+05:30"

def baseline():
    return dict(complete=True, saved_at=MORNING, full_scan_at=MORNING, filters=FILTERS,
                rows=[{"Stock":f"S{i:02d}", CE:30-i, ATM:i, "quote_at":MORNING} for i in range(30)])


class RefreshPolicyTests(unittest.TestCase):
    def test_independent_rankings_and_overlap(self):
        rows = baseline()["rows"]
        self.assertEqual(top_symbols(rows), [f"S{i:02d}" for i in range(10)] +
                         [f"S{i:02d}" for i in range(29,19,-1)])
        same = [dict(r, **{ATM:r[CE]}) for r in rows]
        self.assertEqual(len(top_symbols(same)),10)
        self.assertEqual(leaders([{"Stock":"X",CE:None},{"Stock":"A",CE:2},{"Stock":"B",CE:2}],CE),
                         [{"Stock":"A",CE:2},{"Stock":"B",CE:2}])

    def test_full_first_day_filter_change_legacy_and_force(self):
        saved = baseline()
        for previous, filters, day, force in [
            (None,FILTERS,"2026-11-30",False),
            (dict(saved,full_scan_at=None),FILTERS,"2026-11-30",False),
            (dict(saved,complete=False),FILTERS,"2026-11-30",False),
            (saved,FILTERS,"2026-12-01",False),
            (saved,dict(FILTERS,maximum=8),"2026-11-30",False),
            (saved,FILTERS,"2026-11-30",True)]:
            self.assertIsNone(refresh_targets(previous,filters,day,force_full=force))
        self.assertEqual(len(refresh_targets(saved,FILTERS,"2026-11-30")),20)

    def test_merge_preserves_other_quotes_removes_no_longer_qualified(self):
        saved=baseline()
        fresh=dict(complete=True,saved_at=AFTERNOON,full_scan_at=AFTERNOON,filters=FILTERS,
                   rows=[{"Stock":"S00",CE:5,ATM:3,"quote_at":AFTERNOON}])
        merged=merge_refresh(saved,fresh,["S00","S01"],MORNING)
        self.assertEqual(merged["full_scan_at"],MORNING)
        self.assertEqual(merged["refresh_kind"],"top")
        self.assertEqual(len(merged["rows"]),29)
        by_symbol={r["Stock"]:r for r in merged["rows"]}
        self.assertEqual(by_symbol["S00"]["quote_at"],AFTERNOON)
        self.assertEqual(by_symbol["S02"]["quote_at"],MORNING)
        self.assertNotIn("S01",by_symbol)
        self.assertEqual(validate({"version":1,"snapshot":merged})["snapshot"],merged)
        self.assertEqual(len(saved["rows"]),30)
        with self.assertRaises(ValueError):
            merge_refresh(saved,fresh,["S00"],AFTERNOON)
        with self.assertRaises(ValueError):
            merge_refresh(saved,fresh,["S01"],MORNING)

    def test_begin_limits_worker_universe_and_force_full(self):
        from dhan_visual import mobile_refresh_ui as ui
        saved=baseline()
        universe=[SimpleNamespace(entry=SimpleNamespace(symbol=r["Stock"],lots={FILTERS["expiry"]:100})) for r in saved["rows"]]
        for force,count in [(False,20),(True,30)]:
            state={}
            with patch.object(ui.st,"session_state",state), \
                 patch.object(ui,"load_workspace",return_value={"snapshot":saved}), \
                 patch.object(ui.market_session,"is_refresh_open",return_value=True), \
                 patch.object(ui.market_session,"session_day",return_value="2026-11-30"), \
                 patch.object(ui,"_scope",return_value="key"), \
                 patch.object(ui.cp,"read",return_value=None), \
                 patch("dhan_visual.selective_scan._universe_rows",return_value=universe), \
                 patch.object(ui,"start",return_value={ "future":object() }) as start:
                ui.begin(SimpleNamespace(app_id="TEST1234-100"),universe,FILTERS,force_full=force)
                actual=start.call_args.args[1]
                self.assertEqual(len(actual),count)
                self.assertEqual(set(x.entry.symbol for x in actual),
                    set(r["Stock"] for r in saved["rows"]) if force else set(top_symbols(saved["rows"])))
                self.assertEqual(state[ui.JOB]["base_stamp"],MORNING)

if __name__=="__main__":
    unittest.main()
