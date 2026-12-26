from __future__ import annotations

import time
from unittest import mock

import config
from utils import economy, work_tasks
from tests.web_helpers import GID, OTHER, UID, WebCase


class EconomyApiTests(WebCase):
    async def test_wallet_and_rewards_status(self) -> None:
        await self.db.add_coins(UID, GID, 500)
        st, w = await self.get("/api/wallet")
        self.assertEqual((st, w["coins"]), (200, 500))
        st, r = await self.get("/api/rewards")
        self.assertTrue(r["daily"]["available"] and r["work"]["available"] and r["weekly"]["available"])
        self.assertEqual(r["work"]["cooldown"], config.WORK_COOLDOWN_SECONDS)

    async def test_daily_claim_rules_and_extras(self) -> None:
        before = (await self.db.get_or_create_currency(UID, GID))["coins"]
        st, d = await self.post("/api/rewards/daily")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(d["coins"], economy.DAILY_COINS_MIN + economy.DAILY_STREAK_BONUS_PER_DAY)
        cur = await self.db.get_or_create_currency(UID, GID)
        self.assertGreaterEqual(cur["coins"], before + d["coins"])            # + any achievement coins c.after() paid out
        self.assertGreaterEqual(cur["coins"], d["new_balance"])
        self.assertNotIn("hallo", d)                                          # Halloween ended
        st, again = await self.post("/api/rewards/daily")                     # once per IST day
        self.assertEqual((st, again["code"]), (409, "already_claimed"))

    async def test_work_beg_weekly_cooldowns(self) -> None:
        # Calling work without choice issues a challenge (no free instant payout)
        st, ch = await self.post("/api/rewards/work")
        self.assertEqual((st, ch["stage"]), (200, "challenge"))
        self.assertEqual(len(ch["task"]["options"]), 4)
        # Re-requesting returns the exact same pending shift (anti-reroll)
        st_resumed, ch2 = await self.post("/api/rewards/work")
        self.assertEqual((st_resumed, ch2["resumed"], ch2["task"]["prompt"]), (200, True, ch["task"]["prompt"]))

        # Wrong answer pays 0 coins and puts work on cooldown
        row_task = await self.db._get_or_create_work_row(UID, GID)
        import json as _json
        correct_idx = _json.loads(row_task["pending_task_json"])["correct_index"]
        wrong_idx = (correct_idx + 1) % 4
        st_fail, fail_res = await self.post("/api/rewards/work", {"choice": wrong_idx})
        self.assertEqual((st_fail, fail_res["stage"], fail_res["correct"], fail_res["coins"], fail_res["work_streak"]), (200, "result", False, 0, 0))
        st_cd, w2 = await self.post("/api/rewards/work")
        self.assertEqual((st_cd, w2["code"]), (429, "cooldown"))
        self.assertGreater(w2["retry_after"], 0)

        st, b = await self.post("/api/rewards/beg")
        self.assertEqual(st, 200)
        self.assertIn("scene", b)
        st, wk = await self.post("/api/rewards/weekly")
        self.assertEqual(st, 200)
        self.assertNotIn("hallo", wk)                                         # Halloween ended
        self.assertEqual(await self.db.get_item_qty(UID, GID, "mystery_box"), 1)
        self.assertEqual((await self.post("/api/rewards/weekly"))[0], 429)

    async def test_work_shift_correct_bonuses_and_expiry(self) -> None:
        now = int(time.time())
        # Give user a 25m completed session today to activate the +50% Study Focus Bonus
        sid = await self.db.start_session(UID, GID, "physics", None, now - 1500)
        await self.db.end_session(sid, now, "manual_stop")

        fixed = work_tasks.WorkTask(
            id="test_ke",
            role="Physics Lab TA",
            emoji="⚡",
            subject="Physics",
            prompt="Test prompt",
            options=("10 J", "20 J", "30 J", "40 J"),
            correct_index=1,
            explanation="Test explanation.",
        )
        with mock.patch("utils.work_tasks.generate_work_task", return_value=fixed):
            sh = await self.db.start_work_shift(UID, GID, now=now)
        self.assertTrue(sh["success"] and sh["study_bonus_active"])

        # Answer correctly within speed window (5s) -> base + 50% study + 25% speed + 5% streak
        res = await self.db.submit_work_shift(UID, GID, 1, now=now + 5)
        self.assertTrue(res["success"] and res["correct"])
        self.assertEqual(res["work_streak"], 1)
        bd = res["breakdown"]
        self.assertEqual(bd["study_bonus_pct"], config.WORK_STUDY_BONUS_PCT)
        self.assertEqual(bd["speed_bonus_pct"], config.WORK_SPEED_BONUS_PCT)
        self.assertEqual(bd["streak_bonus_pct"], config.WORK_STREAK_STEP_PCT)
        self.assertEqual(res["coins"], bd["base_coins"] + bd["study_coins"] + bd["speed_coins"] + bd["streak_coins"])

        # Next hour shift that expires unanswered triggers abandon penalty and resets streak
        later = now + config.WORK_COOLDOWN_SECONDS + 10
        with mock.patch("utils.work_tasks.generate_work_task", return_value=fixed):
            sh2 = await self.db.start_work_shift(UID, GID, now=later)
        self.assertTrue(sh2["success"])
        exp = await self.db.submit_work_shift(UID, GID, 1, now=later + config.WORK_PENDING_TTL_SECONDS + 5)
        self.assertEqual((exp["success"], exp.get("reason")), (False, "expired"))
        status_after = await self.db.get_work_status(UID, GID, now=later + config.WORK_PENDING_TTL_SECONDS + 6)
        self.assertEqual(status_after["work_streak"], 0)
        self.assertFalse(status_after["available"])

    async def test_shop_buy_flow_and_errors(self) -> None:
        st, s = await self.get("/api/shop")
        self.assertEqual([i["id"] for i in s["items"]][:2], ["mystery_box", "streak_freeze"])
        st, e = await self.post("/api/shop/buy", {"item": "mystery_box"})
        self.assertEqual((st, e["code"]), (402, "insufficient_funds"))
        await self.db.add_coins(UID, GID, 30000)
        st, b = await self.post("/api/shop/buy", {"item": "mystery_box", "quantity": 3})
        self.assertEqual((st, b["total_price"], b["owned_qty"]), (200, 22500, 3))
        coins = (await self.db.get_or_create_currency(UID, GID))["coins"]
        self.assertEqual(coins, b["coins"])
        self.assertGreaterEqual(coins, 30000 - 22500)       # plus any achievement payout (first purchase etc.)
        self.assertEqual(len(b["achievements"]) > 0, coins > 30000 - 22500)
        self.assertEqual((await self.post("/api/shop/buy", {"item": "mystery_box", "quantity": 0}))[0], 400)
        self.assertEqual((await self.post("/api/shop/buy", {"item": "nope"}))[0], 404)
        self.assertEqual((await self.post("/api/shop/buy", {"item": "sugar_rush"}))[0], 400)      # event-only
        await self.db.add_coins(UID, GID, 50000)
        st, t = await self.post("/api/shop/buy", {"item": "title_scholar"})
        self.assertEqual(st, 200)
        self.assertEqual((await self.post("/api/shop/buy", {"item": "title_scholar"}))[1]["code"], "already_owned")

    async def test_bag_use_boost_titles_and_boxes(self) -> None:
        await self.db.add_item(UID, GID, "xp_boost", 1)
        await self.db.add_item(UID, GID, "mystery_box", 1)
        await self.db.add_item(UID, GID, "title_scholar", 1)
        st, bag = await self.get("/api/bag")
        self.assertEqual({i["id"] for i in bag["items"]}, {"xp_boost", "mystery_box", "title_scholar"})
        st, u = await self.post("/api/bag/use", {"item": "xp boost"})
        self.assertEqual((st, u["multiplier"], u["duration_minutes"]), (200, 2, 60))
        self.assertEqual((await self.post("/api/bag/use", {"item": "xp boost"}))[0], 404)         # none left
        self.assertEqual((await self.post("/api/bag/use", {"item": "mystery_box"}))[0], 400)
        st, bag = await self.get("/api/bag")
        self.assertEqual(bag["effects"][0]["id"], "xp_boost")
        self.assertEqual((await self.post("/api/bag/title", {"title": "The Scholar"}))[1]["equipped_title"], "The Scholar")
        self.assertEqual((await self.post("/api/bag/title", {"title": "Legend"}))[0], 403)       # not owned
        self.assertEqual((await self.post("/api/bag/title", {"title": "Nonsense"}))[0], 404)
        self.assertIsNone((await self.post("/api/bag/title", {"title": None}))[1]["equipped_title"])
        with mock.patch("random.choices", return_value=[{"kind": "coins", "min": 50, "max": 50, "weight": 1}]):
            st, o = await self.post("/api/bag/open", {"box": "mystery"})
        self.assertEqual((st, o["openings"][0]["kind"]), (200, "mystery"))
        self.assertEqual(await self.db.get_item_qty(UID, GID, "mystery_box"), 0)
        self.assertEqual((await self.post("/api/bag/open", {"box": "auto"}))[0], 404)

    async def test_open_hallo_boxes(self) -> None:
        await self.db.add_item(UID, GID, "hbox_common", 3)
        await self.db.add_item(UID, GID, "hbox_rare", 1)
        st, o = await self.post("/api/bag/open", {"box": "common", "qty": 5})
        self.assertEqual((st, o["code"]), (409, "insufficient"))
        st, o = await self.post("/api/bag/open", {"box": "all"})
        self.assertEqual(st, 200)
        self.assertEqual(len(o["openings"]), 2)
        cur = await self.db.get_or_create_currency(UID, GID)
        self.assertGreaterEqual(cur["coins"], sum(x["coins"] for x in o["openings"]))   # + achievement payouts
        self.assertEqual(cur["candy"], sum(x["candy"] for x in o["openings"]))
        self.assertEqual(cur["boxes_opened"], 4)
        self.assertEqual((await self.post("/api/bag/open", {"box": "purple-ish"}))[0], 400)

    async def test_top3_perks_view_activates_like_bot(self) -> None:
        sid = await self.db.start_session(UID, GID, None, None, int(time.time()) - 3600)
        await self.db.end_session(sid, int(time.time()), "manual_stop")
        st, p = await self.get("/api/perks")
        self.assertEqual((p["my_rank"], p["status"]), (1, "activated"))
        self.assertEqual(p["perk"]["coins"], 120)
        st, p = await self.get("/api/perks")
        self.assertEqual(p["status"], "claimed")
        self.assertEqual(await self.db.get_item_qty(UID, GID, "mystery_box"), 1)
        st, p = await self.get("/api/perks", OTHER)
        self.assertEqual(p["status"], "outside")

    async def test_csrf_header_required(self) -> None:
        r = await self.client.post("/api/rewards/work", headers={"Cookie": self.headers()["Cookie"]})
        self.assertEqual(r.status, 403)

    async def test_mystery_box_daily_open_limit_and_cross_guild_cap(self) -> None:
        await self.db.add_item(UID, GID, "mystery_box", 7)
        with mock.patch("random.choices", return_value=[{"kind": "coins", "min": 100, "max": 100, "weight": 1}]):
            for expected_opened in range(1, economy.MYSTERY_BOX_DAILY_OPEN_LIMIT + 1):
                st, o = await self.post("/api/bag/open", {"box": "mystery"})
                self.assertEqual(st, 200)
                self.assertEqual(o["openings"][0]["opened_today"], expected_opened)
            # 6th open on same IST day must be rejected and preserve inventory
            st, err = await self.post("/api/bag/open", {"box": "mystery"})
            self.assertEqual((st, err["code"]), (429, "daily_open_limit"))
            self.assertEqual(await self.db.get_item_qty(UID, GID, "mystery_box"), 2)

            # Trying in another guild as the same person must ALSO hit the 5/day limit
            await self.db.add_item(UID, GID + 1, "mystery_box", 1)
            alt = await self.db.open_mystery_box(UID, GID + 1)
            self.assertEqual((alt["success"], alt.get("reason")), (False, "daily_open_limit"))

            # Next IST day resets the daily limit
            tomorrow = int(time.time()) + 86400
            next_open = await self.db.open_mystery_box(UID, GID, now=tomorrow)
            self.assertTrue(next_open["success"])
            self.assertEqual(next_open["opened_today"], 1)

    async def test_mystery_box_buy_limit_and_inventory_cap(self) -> None:
        await self.db.add_coins(UID, GID, 5_000_000)
        # Cannot buy 6 mystery boxes in one day
        st, err = await self.post("/api/shop/buy", {"item": "mystery_box", "quantity": 6})
        self.assertEqual((st, err["code"]), (429, "daily_buy_limit"))

        # Buy 3 + 2 = 5 succeeds; 6th fails
        st, b1 = await self.post("/api/shop/buy", {"item": "mystery_box", "quantity": 3})
        self.assertEqual((st, b1["quantity"]), (200, 3))
        st, b2 = await self.post("/api/shop/buy", {"item": "mystery_box", "quantity": 2})
        self.assertEqual((st, b2["quantity"]), (200, 2))
        st, err = await self.post("/api/shop/buy", {"item": "mystery_box", "quantity": 1})
        self.assertEqual((st, err["code"]), (429, "daily_buy_limit"))

        # Inventory cap blocks buying more even on a future day if already holding max_inventory
        await self.db.add_item(UID, GID, "mystery_box", economy.MYSTERY_BOX_MAX_INVENTORY)
        inv_err = await self.db.buy_item(UID, GID, "mystery_box", 1, now=int(time.time()) + 86400)
        self.assertEqual((inv_err["success"], inv_err.get("reason")), (False, "inventory_full"))

        # General bulk cap rejects buying 100 items
        st_bulk, e_bulk = await self.post("/api/shop/buy", {"item": "streak_freeze", "quantity": 100})
        self.assertEqual((st_bulk, e_bulk["code"]), (400, "bad_quantity"))
        db_bulk = await self.db.buy_item(UID, GID, "streak_freeze", 100)
        self.assertEqual((db_bulk["success"], db_bulk.get("reason")), (False, "max_buy_limit"))

    async def test_mystery_box_duplicate_title_and_lifetime_earned(self) -> None:
        await self.db.add_item(UID, GID, "title_legend", 1)
        await self.db.add_item(UID, GID, "mystery_box", 2)
        before_curr = await self.db.get_or_create_currency(UID, GID)

        with mock.patch("random.choices", return_value=[{"kind": "item", "item_id": "title_legend", "qty": 1, "weight": 3}]):
            r1 = await self.db.open_mystery_box(UID, GID)
        self.assertTrue(r1["success"])
        self.assertEqual(r1["reward"]["kind"], "xp")
        self.assertEqual(r1["reward"]["duplicate_of"], "title_legend")
        self.assertEqual(await self.db.get_item_qty(UID, GID, "title_legend"), 1)

        with mock.patch("random.choices", return_value=[{"kind": "coins", "min": 2500, "max": 2500, "weight": 1}]):
            r2 = await self.db.open_mystery_box(UID, GID)
        self.assertTrue(r2["success"])
        after_curr = await self.db.get_or_create_currency(UID, GID)
        self.assertEqual(after_curr["coins"], before_curr["coins"] + 2500)
        self.assertEqual(after_curr["lifetime_earned"], before_curr["lifetime_earned"])
