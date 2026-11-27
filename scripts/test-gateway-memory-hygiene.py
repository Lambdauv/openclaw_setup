#!/usr/bin/env python3
"""Unit test for gateway-memory-hygiene.py — mocked systemctl/openclaw via PATH shim; prints PASS/FAIL."""
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
fails = []


def check(cond, msg):
    if not cond:
        fails.append(msg)
        print("FAIL:", msg)


def run_case(name, rss_kb, idle, state=None, extra_env=None):
    """Run the script in a sandbox; return (calls, state_after, stdout)."""
    d = tempfile.mkdtemp(prefix="hyg-")
    shim = os.path.join(d, "bin")
    os.makedirs(shim)
    calls = os.path.join(d, "calls.log")
    for tool in ("systemctl", "openclaw"):
        p = os.path.join(shim, tool)
        with open(p, "w") as f:
            # `openclaw tasks list --json` answers with MOCK_TASKS_JSON (default: no tasks)
            # or fails when MOCK_TASKS_FAIL is set — exercises the real parse path.
            f.write("#!/usr/bin/env bash\necho \"%s $@\" >> %s\n" % (tool, calls) +
                    "if [ \"$1\" = tasks ] && [ \"$2\" = list ]; then\n"
                    "  if [ -n \"$MOCK_TASKS_FAIL\" ]; then exit 1; fi\n"
                    "  echo \"${MOCK_TASKS_JSON:-[]}\"\n"
                    "fi\nexit 0\n")
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
    statef = os.path.join(d, "state.json")
    if state is not None:
        json.dump(state, open(statef, "w"))
    env = dict(os.environ)
    env.update({
        "PATH": shim + os.pathsep + env.get("PATH", ""),
        "HYGIENE_TEST_RSS_KB": str(rss_kb),
        "HYGIENE_TEST_IDLE": "1" if idle else "0",
        "HYGIENE_SIGNAL_TARGET": "test-target",   # no default in the script; must not look like a phone number (export scan)
        "HYGIENE_STATE": statef,
        "HYGIENE_LOG": os.path.join(d, "log"),
        "HYGIENE_SOFT_GB": "2.5", "HYGIENE_HARD_GB": "5",
        "HYGIENE_MIN_GAP_HOURS": "6", "HYGIENE_PING_GAP_HOURS": "1",
        # never read the live gateway log from a test; heap cases pass their own fixture
        "HYGIENE_GW_ERR_LOG": os.path.join(d, "no-such-gateway.err.log"),
        "HYGIENE_HEAP_HARD_GB": "3.6", "HYGIENE_HEAP_WINDOW_MIN": "10",
        # never read the live session stores or chain heartbeats either; saturation cases pass their own fixtures
        "HYGIENE_AGENTS_DIR": os.path.join(d, "no-agents"),
        "HYGIENE_CHAIN_GLOBS": os.path.join(d, "no-chains", "*.hb"),
    })
    if extra_env:
        env.update(extra_env)
    r = subprocess.run([sys.executable, os.path.join(HERE, "gateway-memory-hygiene.py")],
                       capture_output=True, text=True, env=env, timeout=30)
    got_calls = open(calls).read() if os.path.exists(calls) else ""
    st = json.load(open(statef)) if os.path.exists(statef) else {}
    return got_calls, st, r.stdout


GB = 1048576
import time as _t
NOW = _t.time()

# 1: below soft -> no restart
c, st, out = run_case("below-soft", 1.0 * GB, idle=True)
check("restart" not in c, "1: no restart below soft (calls=%r)" % c)

# 2: over soft, NOT idle -> no restart
c, st, out = run_case("soft-busy", 3.0 * GB, idle=False)
check("restart" not in c, "2: no restart when busy")
check("NOT idle" in out, "2: logs busy status")

# 3: over soft, idle, no prior restart -> restart (silent: no ping)
c, st, out = run_case("soft-idle", 3.0 * GB, idle=True)
check("systemctl --user restart openclaw-gateway.service" in c, "3: soft restart fired (calls=%r)" % c)
check("message send" not in c, "3: soft restart is silent")
check(st.get("restarts") == 1, "3: state counted")

# 4: over soft, idle, but within MIN_GAP -> no restart
c, st, out = run_case("soft-gap", 3.0 * GB, idle=True,
                      state={"last_restart_ts": NOW - 3600, "last_ping_ts": 0, "restarts": 1})
check("restart" not in c, "4: gap respected")

# 5: over HARD, busy -> restart anyway + ping
c, st, out = run_case("hard-busy", 6.0 * GB, idle=False)
check("systemctl --user restart openclaw-gateway.service" in c, "5: hard restart fired")
check("message send" in c and "signal" in c, "5: hard restart pings Roger")

# 6: hard again within ping rate-limit -> restart, NO second ping
c, st, out = run_case("hard-ping-limit", 6.0 * GB, idle=False,
                      state={"last_restart_ts": NOW - 7200, "last_ping_ts": NOW - 60, "restarts": 3})
check("systemctl --user restart openclaw-gateway.service" in c, "6: hard restart still fires")
check("message send" not in c, "6: ping rate-limited")

# 7: RSS unresolvable -> no action (shim systemctl returns MainPID empty -> None path)
c, st, out = run_case("no-rss", 0.0001, idle=True, extra_env={"HYGIENE_TEST_RSS_KB": ""})
check("restart" not in c, "7: no action when RSS unresolvable")

# 8: over soft, session-files idle, but an agent task is RUNNING -> no restart.
# 2026-07-29 18:10: a turn blocked on a long exec (julia) touches no session file, so
# mtime-idleness declared "idle" mid-computation; the SOFT restart hung 90s then SIGKILL'd
# the exec and an in-flight Slack delivery. Session mtimes alone are NOT an idleness signal.
c, st, out = run_case("soft-idle-task-running", 3.0 * GB, idle=True,
                      extra_env={"MOCK_TASKS_JSON": '[{"taskId":"t1","status":"running"}]'})
check("restart" not in c, "8: no SOFT restart while an agent task is running (calls=%r)" % c)
check("RUNNING" in out or "running" in out, "8: logs the running-task reason")

# 9: over soft, idle, task registry unverifiable -> no restart (any doubt -> not idle;
# the HARD threshold still owns the wedged-gateway case)
c, st, out = run_case("soft-idle-tasks-fail", 3.0 * GB, idle=True,
                      extra_env={"MOCK_TASKS_FAIL": "1"})
check("restart" not in c, "9: no SOFT restart when tasks list fails (calls=%r)" % c)

# 10: over soft, idle, only settled tasks in the registry -> restart proceeds
# (recovery case: the guard must notice quiet and not deadlock the mitigation)
c, st, out = run_case("soft-idle-tasks-settled", 3.0 * GB, idle=True,
                      extra_env={"MOCK_TASKS_JSON":
                                 '[{"status":"completed"},{"status":"failed"},{"status":"lost"}]'})
check("systemctl --user restart openclaw-gateway.service" in c,
      "10: settled tasks must not block the soft restart (calls=%r)" % c)

# 11: HARD ignores the task gate entirely (restart even with a running task)
c, st, out = run_case("hard-task-running", 6.0 * GB, idle=False,
                      extra_env={"MOCK_TASKS_JSON": '[{"taskId":"t1","status":"running"}]'})
check("systemctl --user restart openclaw-gateway.service" in c,
      "11: HARD restart fires regardless of running tasks")

# 12-13: the REAL `openclaw tasks list --json` shape on 2026.5.20 is an OBJECT {count, runtime, status, tasks: [...]},
# not a list. The parser iterated the dict's keys, threw, and reported "unverifiable" on every run: the SOFT path was
# dead (129 "idle but task registry unverifiable" lines, 0 soft restarts). This mock answered a list, so tests kept passing.
c, st, out = run_case("soft-idle-real-shape-settled", 3.0 * GB, idle=True,
                      extra_env={"MOCK_TASKS_JSON": '{"count":2,"runtime":null,"status":null,"tasks":[{"status":"succeeded"},{"status":"failed"}]}'})
check("systemctl --user restart openclaw-gateway.service" in c,
      "12: real CLI object shape with settled tasks must allow the soft restart (calls=%r out=%r)" % (c, out))
c, st, out = run_case("soft-idle-real-shape-running", 3.0 * GB, idle=True,
                      extra_env={"MOCK_TASKS_JSON": '{"count":1,"tasks":[{"status":"running"}]}'})
check("restart" not in c and ("RUNNING" in out or "running" in out),
      "13: real CLI object shape with a running task blocks the soft restart (calls=%r)" % c)

# 14-17: the crash is a V8 HEAP limit (--max-old-space-size=4096), not RSS. On 2026-10-01 the heap reached 3.95 GB while
# RSS was 2.96 GB, under the 5 GB RSS HARD line: four ABRT crashes 09-21..09-27 that this watchdog could not see.
# Trigger on the gateway's own "memory pressure" heapUsedBytes samples: the MIN over the window (garbage can spike
# one sample; a high floor means live heap) >= HEAP_HARD, counting only samples after the gateway started.
from datetime import datetime as _dt, timezone as _tz, timedelta as _td
def _line(ts, heap):
    return ("%s [diagnostics/memory] memory pressure: level=critical reason=heap_threshold rssBytes=2900000000 "
            "heapUsedBytes=%d thresholdBytes=2147483648 memoryPressureSnapshot=disabled\n"
            % (_dt.fromtimestamp(ts, _tz(_td(hours=-7))).isoformat(timespec="milliseconds"), heap))
def heap_case(name, samples, start_ts, idle=False):
    f = tempfile.mktemp(prefix="gwerr-")
    open(f, "w").write("".join(_line(ts, h) for ts, h in samples))
    return run_case(name, 2.0 * GB, idle=idle, extra_env={
        "HYGIENE_GW_ERR_LOG": f, "HYGIENE_TEST_GW_START_TS": str(start_ts),
        "MOCK_TASKS_JSON": '{"tasks":[{"status":"running"}]}'})
c, st, out = heap_case("heap-hard-sustained", [(NOW - 480, 3.80e9), (NOW - 240, 3.70e9), (NOW - 60, 3.90e9)], NOW - 86400)
check("systemctl --user restart openclaw-gateway.service" in c,
      "14: sustained heap >= 3.6 GB restarts even while busy (calls=%r out=%r)" % (c, out))
check("heap" in out.lower(), "14: logs the heap reason")
c, st, out = heap_case("heap-spike", [(NOW - 480, 2.20e9), (NOW - 240, 3.95e9), (NOW - 60, 2.40e9)], NOW - 86400)
check("restart" not in c, "15: a single heap spike (garbage) must not restart (calls=%r)" % c)
c, st, out = heap_case("heap-pre-restart", [(NOW - 480, 3.80e9), (NOW - 400, 3.90e9)], NOW - 300)
check("restart" not in c, "16: samples from before the gateway started are ignored (no restart loop) (calls=%r)" % c)
c, st, out = heap_case("heap-one-sample", [(NOW - 60, 3.90e9)], NOW - 86400)
check("restart" not in c, "17: one sample is not 'sustained' (calls=%r)" % c)

# 18: gateway start UNKNOWN -> the heap trigger must not act (pre-restart samples would re-trigger a restart
# loop right after a crash/manual restart). Fail safe; the RSS HARD line still stands.
f18 = tempfile.mktemp(prefix="gwerr-")
open(f18, "w").write("".join(_line(ts, h) for ts, h in [(NOW - 480, 3.8e9), (NOW - 60, 3.9e9)]))
c, st, out = run_case("heap-start-unknown", 2.0 * GB, idle=False, extra_env={
    "HYGIENE_GW_ERR_LOG": f18, "HYGIENE_TEST_GW_START_TS": "", "HYGIENE_TEST_NO_PGREP": "1"})
check("restart" not in c, "18: unknown gateway start -> no heap restart (calls=%r out=%r)" % (c, out))


# --- RSS-floor trend alarm (2026-10-04): a leak is a rising floor between spikes; spikes alone are not ---
def _samples(hours, fn):
    return [[NOW - h * 3600, fn(h)] for h in [x / 6 for x in range(int(hours * 6), 0, -1)]]   # one sample per 10 min
flat_spiky = _samples(26, lambda h: 1.2 * GB + (1.8 * GB if int(h * 6) % 6 == 0 else 0))     # 1.2 GB floor, hourly 3 GB spikes
rising = _samples(26, lambda h: 1.0 * GB + (26 - h) * 0.10 * GB)                              # +100 MB/h (the 10-01 leak rate) -> +2.4 GB/24 h
c, st, out = run_case("trend-flat-spiky", 1.2 * GB, idle=False, state={"rss_samples": flat_spiky},
                      extra_env={"HYGIENE_TEST_GW_START_TS": str(NOW - 30 * 3600)})
check("TREND" not in out and "message send" not in c, "19: hourly spikes on a flat floor are not a trend (out=%r)" % out[-300:])
check(len(st.get("rss_samples", [])) >= 150, "19: samples are kept in the state (%d)" % len(st.get("rss_samples", [])))
c, st, out = run_case("trend-rising", 2.3 * GB, idle=False, state={"rss_samples": rising},
                      extra_env={"HYGIENE_TEST_GW_START_TS": str(NOW - 30 * 3600)})
check("TREND" in out and "message send" in c and "signal" in c, "20: a +100 MB/h floor over 24 h alarms (out=%r calls=%r)" % (out[-300:], c))
check(st.get("last_trend_ping_ts", 0) > NOW - 60, "20: trend ping stamped")
c, st, out = run_case("trend-rising-ratelimited", 2.3 * GB, idle=False,
                      state={"rss_samples": rising, "last_trend_ping_ts": NOW - 3600},
                      extra_env={"HYGIENE_TEST_GW_START_TS": str(NOW - 30 * 3600)})
check("TREND" in out and "message send" not in c, "21: trend logged but ping rate-limited to one per day (calls=%r)" % c)
# 2026-11-26: the post-restart warm-up is not a leak. Measured episode (restart 11-25 16:01): 6-h floors 0.66/0.92/1.19/1.31 GB,
# rise 668 MB; every alarm day 10-10..11-26 with a max rise <= 852 MB was such a warm-up, every real incident rose >= 1109 MB.
warm = _samples(26, lambda h: (0.66 if h > 18 else 0.92 if h > 12 else 1.19 if h > 6 else 1.31) * GB)
c, st, out = run_case("trend-warmup", 1.4 * GB, idle=False, state={"rss_samples": warm},
                      extra_env={"HYGIENE_TEST_GW_START_TS": str(NOW - 30 * 3600)})
check("TREND" not in out and "message send" not in c, "22b: a measured post-restart warm-up (+668 MB in one day) does not alarm (out=%r)" % out[-300:])
c, st, out = run_case("trend-restart-in-window", 2.3 * GB, idle=False, state={"rss_samples": rising},
                      extra_env={"HYGIENE_TEST_GW_START_TS": str(NOW - 6 * 3600)})
check("TREND" not in out and "message send" not in c, "22: samples before the gateway's start are dropped, no trend (out=%r)" % out[-200:])
check(all(s[0] >= NOW - 6 * 3600 - 1 for s in st.get("rss_samples", [])), "22: pre-restart samples pruned")

# --- COMPUTE GUARD (2026-10-27): an agent's heavy process inside the gateway cgroup is reniced and pinned, nothing else ---
_spec = importlib.util.spec_from_file_location("hyg", os.path.join(HERE, "gateway-memory-hygiene.py"))
H = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(H)
ALL = list(range(12)); LOW = list(range(8))
def P(pid, cores, age, nice=0, cpus=ALL, cmd="python3 dtc_p2u_scores.py", rss=130000.0, start=None):
    return {"pid": pid, "start": start if start is not None else pid * 10, "cpu_s": cores * age, "age_s": age, "nice": nice,
            "cpus": cpus, "cmd": cmd, "rss_kb": rss}
MAIN = 100
procs = [P(MAIN, 1.0, 3600, cmd="node --max-old-space-size=8192 ..."),               # the gateway itself: never
         P(101, 0.97, 600),                                                         # a Pool worker at nice 0 on all CPUs: act
         P(102, 0.97, 600, nice=15, cpus=LOW),                                      # already compliant: nothing
         P(103, 1.0, 3600, cmd="/home/openclaw/jre/bin/java ... signal-cli"),      # signal-cli: never
         P(104, 1.0, 60),                                                           # too young: nothing yet
         P(105, 0.2, 3600)]                                                         # light: nothing
acts, prev, other = H.guard_decide(procs, {}, NOW, MAIN)
check([a[0] for a in acts] == [101], "23: only the heavy non-compliant worker is acted on (got %r)" % [a[0] for a in acts])
check(str(MAIN) not in prev and "103" not in prev, "23: the gateway and signal-cli are not even tracked")
check(abs(other - 4 * 130000.0) < 1, "23: other RSS sums the four non-exempt processes (%r)" % other)
# the recent delta wins over the lifetime average: 1000 cpu-s over 1200 s, but only +30 cpu-s in the last 600 s
w = P(106, 0, 1200); w["cpu_s"] = 1000.0
acts, _, _ = H.guard_decide([w], {"106": [w["start"], 970.0, NOW - 600]}, NOW, MAIN)
check(acts == [], "24: a worker that went quiet (0.05 cores over the last pass) is left alone")
acts, _, _ = H.guard_decide([w], {"106": [w["start"] + 1, 970.0, NOW - 600]}, NOW, MAIN)
check([a[0] for a in acts] == [106], "24: a reused pid (new start time) falls back to the lifetime rate")
# end to end in the sandbox, dry-run: the log names the pid and says dry-run; no other behaviour changes
fake = json.dumps({"main_pid": MAIN, "procs": procs})
c, st, out = run_case("guard-dry", 1.0 * GB, idle=False,
                      extra_env={"HYGIENE_TEST_CGROUP_PROCS_JSON": fake, "HYGIENE_GUARD_DRY": "1"})
check("guard: pid 101" in out and "[dry-run]" in out and "pid 102" not in out and "pid 100 " not in out,
      "25: the dry run logs exactly the worker (out=%r)" % out[-400:])
check("101" in st.get("guard_prev", {}), "25: the guard's CPU baseline is saved in the state")
check("restart" not in c, "25: the guard never restarts anything")

# --- SATURATION (2026-11-06): the main thread pegged at ~100 % for days slowed every agent ~100x; nothing restarted it ---
# Measured: gateway up 9.5 d, main thread 99.9 % CPU, cloud model calls through it at a median 360 s and 1 tok/s
# (150-200 tok/s after a restart). The RSS rules never fired: RSS swung 2-9 GB with the 03:00 dreaming run and the SOFT
# path waited for an idle window that daytime never has. The verifier and rebuttal turns ended with empty reports
# because 9 model calls fit in their 2-h cap.
CLK = os.sysconf("SC_CLK_TCK")


def agents_fixture(entries):
    """[(session key, file age s)] -> an agents dir with one sessions.json per agent. Every entry's updatedAt is NOW:
    the live agent:main:main is bumped every few minutes while its file sits untouched since June."""
    root = tempfile.mkdtemp(prefix="agents-")
    stores = {}
    for key, age in entries:
        agent = key.split(":")[1]
        sd = os.path.join(root, agent, "sessions")
        os.makedirs(sd, exist_ok=True)
        sid = "s%d" % len(stores.get(agent, {}))
        f = os.path.join(sd, sid + ".jsonl")
        open(f, "w").write("{}\n")
        os.utime(f, (NOW - age, NOW - age))
        stores.setdefault(agent, {})[key] = {"sessionId": sid, "sessionFile": f, "updatedAt": int(NOW * 1000)}
    for agent, d in stores.items():
        json.dump(d, open(os.path.join(root, agent, "sessions", "sessions.json"), "w"))
    return root


AUTOMATED = [("agent:main:cron:aaaa", 30), ("agent:research:subagent:bbbb", 20), ("agent:main:explicit:tier5-x", 40),
             ("agent:main:dreaming-narrative-light-cccc", 50), ("agent:main:main", 150 * 86400)]


def sat_case(name, frac, up_h=72.0, convo=AUTOMATED, state=None, base_age_h=2.2, base_pid=4242, env=None):
    """The main thread used `frac` of a core since a sample base_age_h ago (pid base_pid); the gateway (pid 4242) is up_h old."""
    t0 = 10_000_000
    cur = t0 + int(frac * CLK * base_age_h * 3600)
    st = {"cpu_samples": [[NOW - base_age_h * 3600, base_pid, t0],
                          [NOW - base_age_h * 1800, base_pid, (t0 + cur) // 2]]}
    if state:
        st.update(state)
    e = {"HYGIENE_TEST_MAIN_TICKS": "4242:%d" % cur, "HYGIENE_TEST_GW_START_TS": str(NOW - up_h * 3600),
         "HYGIENE_AGENTS_DIR": agents_fixture(convo),
         "MOCK_TASKS_JSON": '{"tasks":[{"status":"running","runtime":"cron"}]}'}
    if env:
        e.update(env)
    return run_case(name, 2.0 * GB, idle=False, state=st, extra_env=e)


RESTART = "systemctl --user restart openclaw-gateway.service"
c, st, out = sat_case("sat-restart", 0.97)
check(RESTART in c, "26: a main thread at 97%% of a core for 2 h on a 3-day-old gateway restarts it, cron and sub-agent "
                    "turns notwithstanding (calls=%r out=%r)" % (c, out[-400:]))
check("SATURATED" in out, "26: logs SATURATED (out=%r)" % out[-300:])
check("message send" in c and "signal" in c, "26: one ping says what was done")
check(st.get("sat_restarts") == 1 and st.get("last_sat_ping_ts", 0) > NOW - 60, "26: state counts it (%r)" % st)
check(st.get("cpu_samples") == [], "26: samples reset after the restart (%r)" % st.get("cpu_samples"))
c, st, out = sat_case("sat-busy-not-pegged", 0.5)
check(RESTART not in c and "SATURATED" not in out, "27: 50%% of a core is load, not saturation (calls=%r)" % c)
check("main thread 50%" in out, "27: the status line reports the main thread's share (out=%r)" % out[-300:])
c, st, out = sat_case("sat-young", 0.97, up_h=3)
check(RESTART not in c, "28: a 3-h-old gateway is never restarted for saturation (a fresh process pegged by load "
                        "would not be cured, and a loop must be impossible) (calls=%r)" % c)
check("SATURATED" not in out and "97%" in out, "28: logs the share without acting (out=%r)" % out[-300:])
c, st, out = sat_case("sat-conversation", 0.97, convo=AUTOMATED + [("agent:main:slack:channel:c0test", 120)])
check(RESTART not in c, "29: a conversation written 2 min ago defers the restart (calls=%r)" % c)
check("agent:main:slack:channel:c0test" in out, "29: the log names the conversation (out=%r)" % out[-300:])
c, st, out = sat_case("sat-short-history", 0.97, base_age_h=0.5)
check(RESTART not in c, "30: 30 min of history is not 2 h of saturation (calls=%r)" % c)
c, st, out = sat_case("sat-other-pid", 0.97, base_pid=999)
check(RESTART not in c, "31: samples from an earlier gateway pid do not count (calls=%r)" % c)
check([s[1] for s in st.get("cpu_samples", [])] == [4242], "31: only the current pid's sample is kept (%r)"
      % st.get("cpu_samples"))
c, st, out = sat_case("sat-ping-limited", 0.97, state={"last_sat_ping_ts": NOW - 3600})
check(RESTART in c and "message send" not in c, "32: restart again but one ping per day (calls=%r)" % c)
hb_dir = tempfile.mkdtemp(prefix="chains-")
open(os.path.join(hb_dir, "p2x_leg1.hb"), "w").write("x")
c, st, out = sat_case("sat-chain-fresh", 0.97, env={"HYGIENE_CHAIN_GLOBS": os.path.join(hb_dir, "*.hb")})
check(RESTART not in c and st.get("sat_deferrals") == 1, "33: a fresh chain heartbeat defers, counted (calls=%r st=%r)"
      % (c, st.get("sat_deferrals")))
c, st, out = sat_case("sat-chain-budget-spent", 0.97, state={"sat_deferrals": 6},
                      env={"HYGIENE_CHAIN_GLOBS": os.path.join(hb_dir, "*.hb")})
check(RESTART in c and st.get("sat_deferrals") == 0, "33: the deferral budget is bounded (calls=%r)" % c)
# the real /proc parse path and the real session-store path, no hooks
t = H.main_thread_ticks(os.getpid())
check(isinstance(t, int) and t >= 0, "34: reads this process's own main-thread ticks from /proc (%r)" % t)
check(H.main_thread_ticks(2 ** 22 + 7) is None, "34: a missing pid reads None")
H.AGENTS_DIR = agents_fixture(AUTOMATED + [("agent:main:signal:default:direct:roger", 60),
                                           ("agent:main:slack:channel:c0old", 7200)])
live = H.live_conversations()
check(live == ["agent:main:signal:default:direct:roger"], "35: only the fresh channel conversation is live (%r)" % live)
c, st, out = sat_case("sat-record", 0.2, state={"cpu_samples": [[NOW - 5 * 3600, 4242, 9_999_000],
                                                                  [NOW - 2.2 * 3600, 4242, 10_000_000]]})
check(RESTART not in c, "36: 20%% of a core does not restart (calls=%r)" % c)
check(st["cpu_samples"][-1][1:] == [4242, 10_000_000 + int(0.2 * CLK * 2.2 * 3600)]
      and abs(st["cpu_samples"][-1][0] - NOW) < 60, "36: this pass's sample is appended (%r)" % st["cpu_samples"][-1:])
check(all(NOW - s[0] <= 3 * 3600 + 60 for s in st["cpu_samples"]), "36: samples older than window + 1 h are pruned")

# --- GUARD APPLY (2026-11-08): a worker already at nice 19 was left on CPU 9 ---------------------------------------------
# The guard set nice 15 unconditionally; lowering a niceness needs CAP_SYS_NICE, so setpriority raised EACCES and the
# affinity step after it never ran: "pid 3494694 ... -> nice 15, cpus 0-7 [FAILED ([Errno 13] Permission denied)]".
calls = []
def _prio(which, pid, n):
    calls.append(("prio", pid, n))
    if n < 19: raise PermissionError(13, "Permission denied")   # current niceness is 19 in this fake
def _aff(tid, cpus): calls.append(("aff", tid, tuple(sorted(cpus))))
r = H.guard_apply(4242, 19, setprio=_prio, setaff=_aff, tids=[4242, 4243])
check(r == "applied" and ("aff", 4243, tuple(range(8))) in calls and not any(c[0] == "prio" for c in calls),
      "37: a worker already nicer than 15 keeps its niceness and is still pinned to cpus 0-7 (r=%r calls=%r)" % (r, calls))
calls.clear()
r = H.guard_apply(4242, 0, setprio=lambda w, p, n: calls.append(("prio", p, n)), setaff=_aff, tids=[4242])
check(r == "applied" and ("prio", 4242, H.GUARD_NICE) in calls and ("aff", 4242, tuple(range(8))) in calls,
      "37: a nice-0 worker is reniced to 15 and pinned (calls=%r)" % calls)
def _aff_bad(tid, cpus): raise OSError(1, "Operation not permitted")
r = H.guard_apply(4242, 19, setprio=_prio, setaff=_aff_bad, tids=[4242])
check(r.startswith("FAILED"), "37: a failed pin is reported as FAILED, not applied (r=%r)" % r)

# --- SUBTREE (2026-11-26): with Delegate=yes the unit's processes live in main/ and exec/, not in the unit's own cgroup.procs ---
_t = tempfile.mkdtemp(prefix="hyg-cg-")
os.makedirs(os.path.join(_t, "main")); os.makedirs(os.path.join(_t, "exec", "deep"))
open(os.path.join(_t, "cgroup.procs"), "w").write("")
open(os.path.join(_t, "main", "cgroup.procs"), "w").write("111\n")
open(os.path.join(_t, "exec", "cgroup.procs"), "w").write("222\n333\n")
open(os.path.join(_t, "exec", "deep", "cgroup.procs"), "w").write("444\n")
_got = H._unit_pids(_t) if hasattr(H, "_unit_pids") else None
check(_got == [111, 222, 333, 444], "26: the guard reads every process in the unit's subtree (main/, exec/, nested), not only the root (got %r)" % (_got,))
_flat = tempfile.mkdtemp(prefix="hyg-cg-")
open(os.path.join(_flat, "cgroup.procs"), "w").write("555\n")
check((H._unit_pids(_flat) if hasattr(H, "_unit_pids") else None) == [555], "26: an undelegated unit still reads its own cgroup.procs")

print("PASS" if not fails else "FAILED (%d)" % len(fails))
sys.exit(1 if fails else 0)
