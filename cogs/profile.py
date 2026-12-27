import asyncio
import calendar
import io
import time as _time
from datetime import date, datetime, timedelta, timezone

import discord
from PIL import Image, ImageDraw, ImageFont
from discord.ext import commands

import db
import emojis
import points
import roadmaps
import tzutil
from cogs.roadmap import _bar
from platforms import ADAPTERS

PAGE_SIZE = 10
BOARD_TIMEOUT = 180
PROFILE_CACHE_TTL = 60
ACTIVITY_IMAGE_NAME = "noa-activity-heatmap.png"
ACTIVITY_COLORS = (
    (22, 27, 34),
    (14, 68, 41),
    (0, 109, 50),
    (38, 166, 65),
    (57, 211, 83),
)

# Fixed display list. Platforms without an adapter yet render as "coming soon";
# registering a new adapter flips its line live with no profile code change.
KNOWN_PLATFORMS: list[tuple[str, str]] = [
    ("codeforces", "Codeforces"),
    ("leetcode", "LeetCode"),
    ("atcoder", "AtCoder"),
]
PERIODS = ("week", "lastweek", "month", "year", "all")
BARS = "▁▂▃▄▅▆▇█"

_PROFILE_CACHE: dict[tuple[int, int], tuple[float, dict]] = {}


def _rel_time(iso: str | None) -> str:
    if not iso:
        return "unknown"
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return "unknown"
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    secs = (datetime.now(timezone.utc) - then).total_seconds()
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    return f"{int(secs // 86400)}d ago"


def _platform_line(user_id: int, platform: str, label: str, prefix: str, handle_hint: str = "") -> str:
    link = db.get_link(user_id, platform)
    if platform not in ADAPTERS:
        return f"{label}: coming soon"
    if link and link.get("verified"):
        stats = db.get_platform_stats(user_id, platform)
        if stats is None:
            return f"{label}: connected, waiting for first sync"
        return (
            f"{label}: {stats['total_solved']} solved "
            f"(E/M/H: {stats['easy']}/{stats['medium']}/{stats['hard']}) | "
            f"rating {stats['rating'] or 'unrated'} (max {stats['max_rating'] or '—'}) | "
            f"synced {_rel_time(stats['last_synced'])}"
        )
    if link:
        handle = link.get("handle", "")
        return f"{label}: linked, not verified yet. Run `{prefix}link {platform} {handle}`"
    return f"{label}: not connected"


def _progress_line(user_id: int, path_id: str, data: dict) -> tuple[int, int, int]:
    total = roadmaps.total_count(data)
    done_n = len(db.get_done_ids(user_id, path_id))
    pct = round(done_n / total * 100) if total else 0
    return done_n, total, pct


def _period_window(period: str) -> tuple[str, str | None, str]:
    """Return (start_date_str, prev_start_date_str_or_None, title_suffix) for problems boards."""
    if period == "lastweek":
        start, _ = tzutil.last_week_range()
        prev, _ = tzutil.week_before_last_range()
        end = start + timedelta(days=6)
        return start.date().isoformat(), prev.date().isoformat(), f"Last week · {tzutil.fmt_day(start)} – {tzutil.fmt_day(end)}"
    if period == "month":
        start, _ = tzutil.this_month_range()
        return start.date().isoformat(), None, tzutil.fmt_month(start)
    if period == "year":
        start, _ = tzutil.this_year_range()
        return start.date().isoformat(), None, str(start.year)
    if period == "all":
        return "", None, "All time"
    start, _ = tzutil.this_week_range()
    prev, _ = tzutil.last_week_range()
    return start.date().isoformat(), prev.date().isoformat(), f"This week · resets in {tzutil.countdown_to_monday()}"


def _order_uids(uids: list[int], points: dict[int, int], counts: dict[int, int],
                info: dict[int, tuple[int | None, str]]) -> list[int]:
    """Points desc, solved desc, best rating desc (NULLs last), registered_at asc."""

    def key(uid: int):
        best, reg = info.get(uid, (None, ""))
        return (-points.get(uid, 0), -counts.get(uid, 0), best is None, -(best or 0), reg)

    return sorted(uids, key=key)


def ranked_period_rows(member_ids: set[int], names: dict[int, str],
                       start_date: str, prev_start: str | None = None) -> list[dict]:
    """Ordered Problems-board rows for a snapshot window, shared by the
    leaderboard, the podium command and the announce job.

    Ranked by period points desc, solved desc, best rating desc, registered
    asc. Each row: uid/name/points/items/streak/tags/rank_emoji/move.
    """
    verified = {r["user_id"] for r in db.list_verified_links() if r["user_id"] in member_ids}
    uids = sorted(verified)
    pts = db.period_points_batch(uids, start_date)
    counts = db.window_scores(uids, start_date)
    info = db.user_rank_info(uids)
    ordered = _order_uids(uids, pts, counts, info)
    prev_ranks: dict[int, int] = {}
    if prev_start is not None:
        prev_pts = db.period_points_batch(uids, prev_start)
        prev_counts = db.window_scores(uids, prev_start)
        prev_ranks = {uid: i + 1 for i, uid in enumerate(_order_uids(uids, prev_pts, prev_counts, info))}
    dates = db.solve_dates_batch(uids)
    tags = db.verified_platforms_batch(uids, start_date)
    lifetime = db.lifetime_points_batch(uids)
    rows = []
    for rank, uid in enumerate(ordered, start=1):
        cur, _ = db.streak_from_dates(dates.get(uid, []))
        rows.append({
            "uid": uid,
            "name": names.get(uid, str(uid)),
            "points": pts.get(uid, 0),
            "items": counts.get(uid, 0),
            "streak": cur,
            "tags": " ".join(emojis.platform_emoji(p) for p in tags.get(uid, [])) or "—",
            "rank_emoji": emojis.rank_emoji(points.rank_for_points(lifetime.get(uid, 0))),
            "move": _move_arrow(rank, prev_ranks.get(uid)),
        })
    return rows


def _move_arrow(rank: int, prev_rank: int | None) -> str | None:
    if prev_rank is None:
        return "•"
    delta = prev_rank - rank
    if delta > 0:
        return f"▲{delta}"
    if delta < 0:
        return f"▼{-delta}"
    return "="


def _spark(values: list[int]) -> str:
    if not values:
        return "—"
    peak = max(values)
    if peak <= 0:
        return "▁" * len(values)
    return "".join(BARS[min(7, round(v / peak * 7))] for v in values)


def _badges(total: int, clong: int, week_rank: int | None) -> str:
    joined = " · ".join(_badge_list(total, clong, week_rank))
    return joined if joined else "No badges yet — solve to earn!"


def _badge_list(total: int, clong: int, week_rank: int | None) -> list[str]:
    badges: list[str] = []
    if clong >= 100:
        badges.append(f"{emojis.STREAK} Century Streak (100d)")
    elif clong >= 30:
        badges.append(f"{emojis.STREAK} Month Streak (30d)")
    elif clong >= 7:
        badges.append(f"{emojis.STREAK} Week Streak (7d)")
    if total >= 1000:
        badges.append("🏆 1000 Solved")
    elif total >= 500:
        badges.append("⭐ 500 Solved")
    elif total >= 100:
        badges.append("💯 100 Solved")
    if week_rank is not None and week_rank <= 3:
        badges.append(f"{emojis.podium_medal(2)} Top 3 This Week")
    return badges


def progress_bar(done: int, total: int, width: int = 10) -> str:
    """Reusable mini bar, e.g. progress_bar(3, 4) -> '███████░░░'."""
    if total <= 0:
        return "░" * width
    filled = min(width, max(0, round(done / total * width)))
    return "█" * filled + "░" * (width - filled)


def _six_months_before(day: date) -> date:
    month_index = day.year * 12 + day.month - 1 - 6
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _activity_color(count: int) -> tuple[int, int, int]:
    if count <= 0:
        return ACTIVITY_COLORS[0]
    if count <= 2:
        return ACTIVITY_COLORS[1]
    if count <= 5:
        return ACTIVITY_COLORS[2]
    if count <= 9:
        return ACTIVITY_COLORS[3]
    return ACTIVITY_COLORS[4]


def render_activity_heatmap(
    daily_counts: dict[str, int],
    today: date | None = None,
) -> bytes:
    """Render a GitHub-style UTC daily activity grid for the last six months."""
    today = today or datetime.now(timezone.utc).date()
    start = _six_months_before(today)
    grid_start = start - timedelta(days=start.weekday())
    grid_end = today + timedelta(days=6 - today.weekday())
    weeks = (grid_end - grid_start).days // 7 + 1

    tile = 12
    gap = 3
    step = tile + gap
    left = 38
    top = 27
    bottom = 25
    right = 12
    width = left + weeks * step - gap + right
    height = top + 7 * step - gap + bottom
    image = Image.new("RGB", (width, height), (13, 17, 23))
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default()

    for row, label in ((0, "Mon"), (2, "Wed"), (4, "Fri")):
        draw.text((2, top + row * step + 1), label, fill=(139, 148, 158), font=font)

    for col in range(weeks):
        week_start = grid_start + timedelta(days=col * 7)
        if week_start.day <= 7 and week_start.month != (week_start - timedelta(days=7)).month:
            draw.text(
                (left + col * step, 6),
                calendar.month_abbr[week_start.month],
                fill=(139, 148, 158),
                font=font,
            )
        for row in range(7):
            cell_date = week_start + timedelta(days=row)
            if cell_date < start or cell_date > today:
                continue
            count = daily_counts.get(cell_date.isoformat(), 0)
            x = left + col * step
            y = top + row * step
            draw.rounded_rectangle(
                (x, y, x + tile - 1, y + tile - 1),
                radius=2,
                fill=_activity_color(count),
            )

    legend_y = top + 7 * step - gap + 5
    draw.text((left, legend_y), "Less", fill=(139, 148, 158), font=font)
    legend_x = left + 31
    for level, color in enumerate(ACTIVITY_COLORS):
        x = legend_x + level * (tile + 3)
        draw.rounded_rectangle(
            (x, legend_y, x + tile - 1, legend_y + tile - 1),
            radius=2,
            fill=color,
        )
    draw.text(
        (legend_x + len(ACTIVITY_COLORS) * (tile + 3), legend_y),
        "More",
        fill=(139, 148, 158),
        font=font,
    )

    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _activity_heatmap_for_user(user_id: int) -> tuple[bytes, int, int]:
    today = datetime.now(timezone.utc).date()
    start = _six_months_before(today)
    counts = db.daily_sums(user_id, start.isoformat())
    counts = {
        day: count
        for day, count in counts.items()
        if start.isoformat() <= day <= today.isoformat()
    }
    return (
        render_activity_heatmap(counts, today),
        sum(count > 0 for count in counts.values()),
        sum(counts.values()),
    )


def tier_color(week_rank: int | None) -> discord.Color:
    """Gold for top 3, silver for top 10, blue otherwise, grey when unranked."""
    if week_rank is None:
        return discord.Color.dark_grey()
    if week_rank <= 3:
        return discord.Color.gold()
    if week_rank <= 10:
        return discord.Color.light_grey()
    return discord.Color.blurple()


class Profile(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(name="profile")
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def profile(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        """Tabbed Components V2 profile: Overview / Platforms / Roadmap / Activity."""
        target = member or ctx.author
        if target.bot:
            await ctx.send("Bots don't have profiles.")
            return
        if await asyncio.to_thread(db.get_user, target.id) is None:
            await ctx.send(f"{target.display_name} isn't registered yet.")
            return
        data = await asyncio.to_thread(
            _cached_profile_data,
            ctx.guild,
            target.id,
            ctx.prefix,
        )
        view = ProfileView(
            ctx.author.id,
            ctx.prefix,
            ctx.guild,
            target.id,
            target.display_name,
            data,
            avatar_url=target.display_avatar.url,
        )
        msg = await ctx.send(view=view)
        view.message = msg

    @commands.group(name="leaderboard", invoke_without_command=True)
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def leaderboard(self, ctx: commands.Context) -> None:
        """Server leaderboard: Problems solved (default) or Roadmap. 10 per page."""
        if ctx.guild is None:
            await ctx.send("Run this command in a server, not DMs.")
            return
        view = await asyncio.to_thread(LeaderboardView, ctx.author.id, ctx.prefix, ctx.guild)
        embed = await asyncio.to_thread(view.render)
        if embed is None:
            await ctx.send(f"Set your path first (use `{ctx.prefix}paths`).")
            return
        msg = await ctx.send(embed=embed, view=view)
        view.message = msg

    @leaderboard.command(name="podium")
    async def podium(self, ctx: commands.Context) -> None:
        """Show last week's top 3 by points."""
        if ctx.guild is None:
            await ctx.send("Run this command in a server, not DMs.")
            return
        member_ids = {m.id for m in ctx.guild.members if not m.bot}
        names = {m.id: m.display_name for m in ctx.guild.members}
        start, _ = tzutil.last_week_range()
        rows = await asyncio.to_thread(
            ranked_period_rows,
            member_ids,
            names,
            start.date().isoformat(),
        )
        top = [r for r in rows if r["points"] > 0][:3]
        embed = discord.Embed(title="Podium — last week", color=discord.Color.gold())
        if not top:
            embed.description = "No podium yet — nobody scored last week."
        else:
            embed.description = "\n".join(
                f"{emojis.podium_medal(i)} **{r['name']}** — {r['points']} pts · {r['items']} solved"
                for i, r in enumerate(top)
            )[:4000]
        await ctx.send(embed=embed)

    @commands.command(name="ranks")
    async def ranks(self, ctx: commands.Context) -> None:
        """Show all points ranks, thresholds, weights and your progress."""
        embed = discord.Embed(title="Points ranks", color=discord.Color.gold())
        embed.description = "\n".join(
            f"{emojis.rank_emoji(r['name'])} **{r['name']}** — {r['threshold']}+ pts"
            for r in points.RANKS
        )[:4000]
        embed.add_field(
            name="Weights",
            value=f"Easy {points.EASY_POINTS} · Medium {points.MEDIUM_POINTS} · Hard {points.HARD_POINTS}",
            inline=False,
        )
        user = await asyncio.to_thread(db.get_user, ctx.author.id)
        if user is not None:
            total = await asyncio.to_thread(db.lifetime_points, ctx.author.id)
            cur, nxt, _into, need = points.progress_to_next(total)
            if nxt is None:
                progress = f"{emojis.rank_emoji(cur)} **{cur}** — {total} pts · max rank!"
            else:
                progress = (
                    f"{emojis.rank_emoji(cur)} **{cur}** — {total} pts · "
                    f"{need} more to {emojis.rank_emoji(nxt)} **{nxt}**"
                )
            embed.add_field(name="You", value=progress[:1024], inline=False)
        await ctx.send(embed=embed)


def _compute_profile_data(guild: discord.Guild | None, target_id: int, prefix: str) -> dict:
    """All numbers for every tab. Callers go through the 60s cache below."""
    import dsa_library as _dsa

    user = db.get_user(target_id) or {}
    paths = roadmaps.load_roadmaps()
    pid = user.get("active_path")
    data = paths.get(pid, {}) if pid else {}
    if pid and data:
        done_n, total, pct = _progress_line(target_id, pid, data)
        path_title = str(data.get("title", pid))
    else:
        path_title, done_n, total, pct = str(pid or "—"), 0, 0, 0
    rcur, rlong = db.get_streaks(target_id)
    totals = db.platform_totals(target_id)
    lifetime_points = db.lifetime_points(target_id)
    rank_name, next_rank, points_into_rank, points_to_next = points.progress_to_next(lifetime_points)
    rank_span = points_into_rank + points_to_next
    rank_pct = round(points_into_rank / rank_span * 100) if rank_span else 100
    ccur, clong = db.coding_streak(target_id)
    plat_lines = [_platform_line(target_id, plat, label, prefix) for plat, label in KNOWN_PLATFORMS]
    plat_lines.append(
        f"Total: {totals['total']} solved across verified platforms | "
        f"coding streak {emojis.STREAK} {ccur}d (longest {clong}d)"
    )
    lib = _dsa.load_dsa()
    learned = db.learned_ids(target_id)
    dsa_total = sum(len(_dsa.entries_of(d)) for d in lib.values())
    dsa_cats = []
    for category, cat_data in lib.items():
        entries = _dsa.entries_of(cat_data)
        got = sum(1 for e in entries if str(e.get("id")) in learned)
        dsa_cats.append(f"{cat_data.get('title', category)}: {got}/{len(entries)}")
    week_start, _ = tzutil.this_week_range()
    week_scores: dict[int, int] = {}
    week_rank: int | None = None
    if guild is not None:
        member_ids = {m.id for m in guild.members if not m.bot}
        verified = {r["user_id"] for r in db.list_verified_links() if r["user_id"] in member_ids}
        if target_id in verified:
            uids = sorted(verified)
            start_date = week_start.date().isoformat()
            pts = db.period_points_batch(uids, start_date)
            counts = db.window_scores(uids, start_date)
            ordered = _order_uids(uids, pts, counts, db.user_rank_info(uids))
            week_rank = ordered.index(target_id) + 1
            week_scores = counts
    week_solved = week_scores.get(target_id, 0)
    week_days = [(week_start + timedelta(days=i)).date().isoformat() for i in range(7)]
    sums = db.daily_sums(target_id, week_days[0])
    spark_vals = [sums.get(day, 0) for day in week_days]
    return {
        "user": user, "path_title": path_title, "done_n": done_n, "total": total, "pct": pct,
        "rcur": rcur, "rlong": rlong, "totals": totals, "ccur": ccur, "clong": clong,
        "lifetime_points": lifetime_points, "rank_name": rank_name, "next_rank": next_rank,
        "points_into_rank": points_into_rank, "points_to_next": points_to_next,
        "rank_pct": rank_pct,
        "plat_lines": plat_lines, "dsa_total": dsa_total, "dsa_learned": len(learned),
        "dsa_cats": dsa_cats, "week_solved": week_solved, "week_rank": week_rank,
        "spark": _spark(spark_vals), "spark_total": sum(spark_vals),
        "badges": _badges(totals["total"], clong, week_rank),
    }


def _cached_profile_data(guild: discord.Guild | None, target_id: int, prefix: str) -> dict:
    key = (getattr(guild, "id", 0) or 0, target_id)
    now = _time.monotonic()
    hit = _PROFILE_CACHE.get(key)
    if hit and now - hit[0] < PROFILE_CACHE_TTL:
        return hit[1]
    data = _compute_profile_data(guild, target_id, prefix)
    _PROFILE_CACHE[key] = (now, data)
    return data


class ProfileView(discord.ui.LayoutView):
    """Components V2 profile with invoker-only Overview, Platforms, Roadmap, and Activity tabs."""

    TABS = ("overview", "platforms", "roadmap", "activity")
    TAB_LABELS = {
        "overview": "Overview",
        "platforms": "Platforms",
        "roadmap": "Roadmap",
        "activity": "Activity",
    }

    def __init__(
        self,
        owner_id: int,
        prefix: str,
        guild: discord.Guild | None,
        target_id: int,
        display_name: str,
        data: dict,
        tab: str = "overview",
        avatar_url: str | None = None,
        activity_image: bytes | None = None,
        activity_summary: tuple[int, int] = (0, 0),
    ) -> None:
        super().__init__(timeout=BOARD_TIMEOUT)
        self.owner_id = owner_id
        self.prefix = prefix
        self.guild = guild
        self.target_id = target_id
        self.display_name = display_name
        self.data = data
        self.tab = tab if tab in self.TABS else "overview"
        self.avatar_url = avatar_url
        self.activity_image = activity_image
        self.activity_summary = activity_summary
        self.message: discord.Message | None = None
        self._build_layout()

    def _tab_content(self) -> str:
        d = self.data
        user = d["user"]
        if self.tab == "overview":
            weekly_rank = f"#{d['week_rank']} this week" if d["week_rank"] else "Unranked this week"
            if d["next_rank"]:
                rank_progress = (
                    f"{d['rank_pct']}% to **{emojis.rank_emoji(d['next_rank'])} "
                    f"{d['next_rank']}** · {d['points_to_next']} points remaining"
                )
            else:
                rank_progress = "Maximum rank reached"
            top_badges = _badge_list(d["totals"]["total"], d["clong"], d["week_rank"])[:3]
            badges = " · ".join(top_badges) if top_badges else "No badges yet — solve to earn!"
            rank_bar = progress_bar(
                d["points_into_rank"] if d["next_rank"] else 1,
                d["points_into_rank"] + d["points_to_next"] if d["next_rank"] else 1,
            )
            return (
                f"## {emojis.rank_emoji(d['rank_name'])} {d['rank_name']} · "
                f"{d['lifetime_points']} points\n"
                f"`{rank_bar}` "
                f"{rank_progress}\n\n"
                f"**{weekly_rank}** · {d['week_solved']} solved this week\n"
                f"**Coding streak** · {emojis.STREAK} {d['ccur']}d "
                f"(longest {d['clong']}d)\n"
                f"**Roadmap** · {progress_bar(d['done_n'], d['total'])} "
                f"{d['pct']}% ({d['done_n']}/{d['total']})\n"
                f"**DSA learned** · {progress_bar(d['dsa_learned'], d['dsa_total'])} "
                f"{d['dsa_learned']}/{d['dsa_total']}\n\n"
                f"**Badges** · {badges}"
            )
        if self.tab == "platforms":
            return (
                "## Coding platforms\n"
                + "\n".join(f"• {line}" for line in d["plat_lines"])
                + f"\n\n**Last 7 days** · `{d['spark']}` ({d['spark_total']} solved)"
            )
        if self.tab == "activity":
            active_days, total = self.activity_summary
            return (
                "## Last 6 months\n"
                f"**{active_days}** active days · **{total}** solves\n"
                "Daily counts combine your verified coding platforms."
            )
        return (
            f"## {d['path_title']}\n"
            f"`{_bar(d['pct'])}` **{d['pct']}%** · {d['done_n']}/{d['total']} items\n\n"
            f"**Experience** · {user.get('experience_level') or '—'}\n"
            f"**Hours per week** · {user.get('weekly_hours') or '—'}\n"
            f"**Goal** · {user.get('goal') or '—'}\n"
            f"**Registered** · {str(user.get('registered_at', '—'))[:10]}\n"
            f"**Roadmap streak** · {emojis.STREAK} {d['rcur']}d current · {d['rlong']}d longest"
        )

    def _build_layout(self) -> None:
        header_text = discord.ui.TextDisplay(
            f"# {self.display_name}\n{self.data['user'].get('bio') or 'No bio yet.'}"
        )
        if self.avatar_url:
            header = discord.ui.Section(
                header_text,
                accessory=discord.ui.Thumbnail(
                    media=self.avatar_url,
                    description=f"{self.display_name}'s avatar",
                ),
            )
        else:
            header = header_text
        buttons = []
        for key in self.TABS:
            button = discord.ui.Button(
                label=self.TAB_LABELS[key],
                style=discord.ButtonStyle.primary if key == self.tab else discord.ButtonStyle.secondary,
                disabled=(key == self.tab),
            )
            button.callback = self._make_tab_callback(key)
            buttons.append(button)
        children = [
            header,
            discord.ui.Separator(),
            discord.ui.TextDisplay(self._tab_content()),
        ]
        if self.tab == "activity" and self.activity_image is not None:
            children.append(
                discord.ui.MediaGallery(
                    discord.MediaGalleryItem(
                        media=f"attachment://{ACTIVITY_IMAGE_NAME}",
                        description="Daily coding activity over the last six months",
                    )
                )
            )
        children.extend((discord.ui.Separator(), discord.ui.ActionRow(*buttons)))
        container = discord.ui.Container(
            *children,
            accent_color=tier_color(self.data["week_rank"]),
        )
        self.add_item(container)

    def _make_tab_callback(self, key: str):
        async def show(interaction: discord.Interaction) -> None:
            data = await asyncio.to_thread(
                _cached_profile_data,
                self.guild,
                self.target_id,
                self.prefix,
            )
            activity_image = None
            activity_summary = (0, 0)
            attachments = []
            if key == "activity":
                activity_image, active_days, total = await asyncio.to_thread(
                    _activity_heatmap_for_user,
                    self.target_id,
                )
                activity_summary = (active_days, total)
                attachments = [
                    discord.File(io.BytesIO(activity_image), filename=ACTIVITY_IMAGE_NAME)
                ]
            view = ProfileView(
                self.owner_id,
                self.prefix,
                self.guild,
                self.target_id,
                self.display_name,
                data,
                key,
                avatar_url=self.avatar_url,
                activity_image=activity_image,
                activity_summary=activity_summary,
            )
            await interaction.response.edit_message(view=view, attachments=attachments)
            view.message = interaction.message

        return show

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This isn't your menu.", ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        def disable_buttons(items) -> None:
            for item in items:
                if isinstance(item, discord.ui.Button):
                    item.disabled = True
                disable_buttons(getattr(item, "children", ()))

        disable_buttons(self.children)
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class LeaderboardView(discord.ui.View):
    """Problems board with periods (default This week) + unchanged Roadmap board. Invoker-only."""

    def __init__(self, owner_id: int, prefix: str, guild: discord.Guild) -> None:
        super().__init__(timeout=BOARD_TIMEOUT)
        self.owner_id = owner_id
        self.prefix = prefix
        self.guild = guild
        self.page = 0
        self.mode: str = "all"  # legacy roadmap toggle: all/week (roadmap board only)
        self.period: str = "week"  # problems board: week/lastweek/month/year/all
        self.board: str = "problems"  # or "roadmap"
        self.message: discord.Message | None = None
        # Roadmap board context (resolved lazily so Problems works without a path).
        paths = roadmaps.load_roadmaps()
        self._roadmap_pid: str | None = None
        self._roadmap_title: str = ""
        user = db.get_user(owner_id)
        pid = (user or {}).get("active_path")
        if pid and pid in paths:
            self._roadmap_pid = pid
            self._roadmap_title = str(paths[pid].get("title", pid))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            try:
                await interaction.response.send_message("This isn't your menu.", ephemeral=True)
            except discord.HTTPException:
                pass
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    def _member_maps(self) -> tuple[set[int], dict[int, str]]:
        members = [m for m in self.guild.members if not m.bot]
        return {m.id for m in members}, {m.id: m.display_name for m in members}

    def _roadmap_rows(self) -> list[dict]:
        """Existing roadmap behavior, unchanged: zeros included at the bottom."""
        import roadmaps as _rm

        assert self._roadmap_pid is not None
        paths = _rm.load_roadmaps()
        data = paths.get(self._roadmap_pid, {})
        total = _rm.total_count(data)
        member_ids, names = self._member_maps()
        since = db.week_cutoff_iso() if self.mode == "week" else None
        counts = db.board_counts(self._roadmap_pid, since)
        rows: list[dict] = []
        for u in db.list_users():
            uid = u["user_id"]
            if uid not in member_ids:
                continue  # left the server (or not cached) — skip
            cnt, last = counts.get(uid, (0, None))
            current, _ = db.get_streaks(uid)
            pct = round(cnt / total * 100) if total else 0
            rows.append(
                {"uid": uid, "name": names.get(uid, u.get("username", str(uid))), "items": cnt, "last": last or "",
                 "pct": pct, "streak": current}
            )
        # Rank: items desc, tie-break by who reached the count first (earliest last completion).
        rows.sort(key=lambda r: (-r["items"], r["last"]))
        return rows

    def _problems_rows(self) -> list[dict]:
        member_ids, names = self._member_maps()
        if self.period == "all":
            board = db.problems_board()
            in_scope = [r for r in board if r["user_id"] in member_ids]
            ids = [r["user_id"] for r in in_scope]
            totals = {r["user_id"]: r["total"] for r in in_scope}
            lifetime = db.lifetime_points_batch(ids)
            ordered = _order_uids(ids, lifetime, totals, db.user_rank_info(ids))
            dates = db.solve_dates_batch(ids)
            tags = db.verified_platforms_batch(ids)
            rows: list[dict] = []
            for rank, uid in enumerate(ordered, start=1):
                cur, _ = db.streak_from_dates(dates.get(uid, []))
                rows.append({
                    "uid": uid,
                    "name": names.get(uid, str(uid)),
                    "points": lifetime.get(uid, 0),
                    "items": totals.get(uid, 0),
                    "streak": cur,
                    "tags": " ".join(emojis.platform_emoji(p) for p in tags.get(uid, [])) or "—",
                    "rank_emoji": emojis.rank_emoji(points.rank_for_points(lifetime.get(uid, 0))),
                    "move": None,
                })
            return rows
        start_date, prev_start, _ = _period_window(self.period)
        return ranked_period_rows(member_ids, names, start_date, prev_start)

    def render(self) -> discord.Embed | None:
        if self.board == "roadmap" and self._roadmap_pid is None:
            return None
        if self.board == "problems":
            rows = self._problems_rows()
            if self.period == "all":
                title = "Leaderboard — Problems solved (All time)"
            else:
                _, _, suffix = _period_window(self.period)
                title = f"Leaderboard — Problems solved ({suffix})"
            embed = discord.Embed(title=title, color=discord.Color.gold())
            if not rows:
                embed.description = "Nobody on the board yet. Link an account and solve something!"
            else:
                lines = []
                for rank, r in enumerate(rows[self.page * PAGE_SIZE:(self.page + 1) * PAGE_SIZE], start=self.page * PAGE_SIZE + 1):
                    move = f" {r['move']}" if r.get("move") else ""
                    lines.append(
                        f"{r['rank_emoji']} **{r['name']}** — {r['points']} pts · {r['items']} solved · {emojis.STREAK} {r['streak']}d{move}\n"
                        f"└ {r['tags']}"
                    )
                embed.description = "\n".join(lines)[:4000]
            pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
            self.page = max(0, min(self.page, pages - 1))
            embed.set_footer(text=f"Page {self.page + 1}/{pages} · Easy 1 · Medium 3 · Hard 10 · Not on the board? Link an account with {self.prefix}link")
            self._refresh_buttons(pages)
            return embed
        mode_label = "All time" if self.mode == "all" else "This week"
        rows = self._roadmap_rows()
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        self.page = max(0, min(self.page, pages - 1))
        embed = discord.Embed(title=f"Leaderboard — {self._roadmap_title} ({mode_label})", color=discord.Color.gold())
        if not rows:
            embed.description = "Nobody on the board yet. Be the first — finish an item!"
        else:
            lines = []
            for rank, r in enumerate(rows[self.page * PAGE_SIZE:(self.page + 1) * PAGE_SIZE], start=self.page * PAGE_SIZE + 1):
                lines.append(f"{emojis.podium_medal(rank - 1)} **{r['name']}** — {r['items']} items · {r['pct']}% · {emojis.STREAK} {r['streak']}d")
            embed.description = "\n".join(lines)[:4000]
        embed.set_footer(text=f"Page {self.page + 1}/{pages}")
        self._refresh_buttons(pages)
        return embed

    def _refresh_buttons(self, pages: int) -> None:
        for child in self.children:
            if not isinstance(child, discord.ui.Button):
                continue
            cid = child.custom_id
            if cid == "lb_prev":
                child.disabled = self.page <= 0
            elif cid == "lb_next":
                child.disabled = self.page >= pages - 1
            elif cid == "lb_toggle":
                child.disabled = self.board != "roadmap"
            elif cid and cid.startswith("lb_p_"):
                child.disabled = self.board != "problems"

    async def _rerender(self, interaction: discord.Interaction) -> None:
        embed = await asyncio.to_thread(self.render)
        await interaction.response.edit_message(embed=embed, view=self)
        self.message = interaction.message

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary, custom_id="lb_prev")
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page -= 1
        await self._rerender(interaction)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary, custom_id="lb_next")
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page += 1
        await self._rerender(interaction)

    @discord.ui.button(label="⇄ All time / Week", style=discord.ButtonStyle.primary, custom_id="lb_toggle")
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.board != "roadmap":
            await interaction.response.send_message(
                "Period buttons above control the Problems board.", ephemeral=True
            )
            return
        self.mode = "week" if self.mode == "all" else "all"
        self.page = 0
        await self._rerender(interaction)

    @discord.ui.button(label="⇄ Problems / Roadmap", style=discord.ButtonStyle.primary, custom_id="lb_board")
    async def board_toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.board = "roadmap" if self.board == "problems" else "problems"
        self.page = 0
        embed = self.render()
        if embed is None:
            await interaction.response.send_message(
                f"Set your path first (use `{self.prefix}paths`).", ephemeral=True
            )
            self.board = "problems"
            return
        await interaction.response.edit_message(embed=embed, view=self)
        self.message = interaction.message

    @discord.ui.button(label="Week", style=discord.ButtonStyle.secondary, custom_id="lb_p_week")
    async def p_week(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.period = "week"
        self.page = 0
        await self._rerender(interaction)

    @discord.ui.button(label="Last wk", style=discord.ButtonStyle.secondary, custom_id="lb_p_lastweek")
    async def p_lastweek(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.period = "lastweek"
        self.page = 0
        await self._rerender(interaction)

    @discord.ui.button(label="Month", style=discord.ButtonStyle.secondary, custom_id="lb_p_month")
    async def p_month(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.period = "month"
        self.page = 0
        await self._rerender(interaction)

    @discord.ui.button(label="Year", style=discord.ButtonStyle.secondary, custom_id="lb_p_year")
    async def p_year(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.period = "year"
        self.page = 0
        await self._rerender(interaction)

    @discord.ui.button(label="All", style=discord.ButtonStyle.secondary, custom_id="lb_p_all")
    async def p_all(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.period = "all"
        self.page = 0
        await self._rerender(interaction)


async def setup(bot: commands.Bot) -> None:

    await bot.add_cog(Profile(bot))
