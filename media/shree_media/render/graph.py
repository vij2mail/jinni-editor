# ruff: noqa
# mypy: ignore-errors
"""The render filter graph: overlays + frame/sample-exact trim in one ffmpeg pass.

Ported UNCHANGED from the laptop's tools/pro/render_edit_pro.py (``frame_ranges``, ``build_graph``,
``voice_chain``); only asset paths now go through the ``P`` argument. Without a "pro" section the
graph is identical to render_edit_v3.py's (test_render_graph.py checks both against the laptop
scripts' output for the Gemini plans).
"""

SR = 48000


def frame_ranges(plan, fps, nframes):
    fr = []
    cuts = []
    if plan.get("pro", {}).get("audio", {}).get("enabled"):
        cuts = [int(round(x * fps)) for x in plan["pro"]["camera"]["range"]]
    for k in plan["keepRanges"]:
        a = int(round(k["start"] * fps))
        b = min(int(round(k["end"] * fps)), nframes)
        pts = [a] + [c for c in cuts if a < c < b] + [b]
        for x, y in zip(pts, pts[1:]):
            if y > x:
                fr.append((x, y))
    return fr


def build_graph(
    plan,
    W,
    H,
    fps,
    D,
    franges,
    a_offset,
    voice_gain_db=None,
    voice_lat=0,
    P=str,
    exact_color=False,
    final_peak=None,
    audio_track=False,
):
    """(extra ffmpeg inputs, filter lines). Input 0 = the Shimmer/pro intermediate, input 1 = the ORIGINAL
    (audio). ``P`` maps a plan file path (assets/...) to a local path. ``exact_color`` (profile.HQ_1080):
    RGBA overlays are converted to YUV with the BT.709 matrix and accurate rounding (FFmpeg's automatic
    conversion would use BT.601), the picture itself is never converted. Off: the laptop graph, unchanged.
    ``audio_track`` (profile.HQ_1080, M2-13): the audio is mastered beforehand (``shree_media.mastering.source``,
    cut by the same frame ranges) and muxed as it is; the graph is picture only."""
    from shree_media.render.profile import ENCODE_YUV

    rgba = f"format=rgba,{ENCODE_YUV},format=yuva420p" if exact_color else "format=rgba"
    inputs, fc = [], []
    fc.append(
        f"[0:v]setpts=N/({fps}*TB),format=yuv420p[v0]"
    )  # frame-index clock: frame n is at n/fps exactly
    cur, idx = "v0", 2  # input 1 = original (audio)
    sx, sy = W / 1920.0, H / 1080.0

    def ov(lbl, x=0, y=0, en=None):
        nonlocal cur
        o = lbl + "o"
        e = f":enable='{en}'" if en else ""
        fc.append(f"[{cur}][{lbl}]overlay={int(round(x * sx))}:{int(round(y * sy))}:eof_action=pass{e}[{o}]")
        cur = o

    for br in plan["broll"]:
        d, st, fd = br["duration"], br["source_start"], br["fade"]
        inputs += ["-t", str(d), "-i", P(br["file"])]
        fc.append(
            f"[{idx}:v]fps={fps},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},format=yuva420p,"
            f"fade=t=in:st=0:d={fd}:alpha=1,fade=t=out:st={d - fd}:d={fd}:alpha=1,setpts=PTS-STARTPTS+{st}/TB[b{idx}]"
        )
        ov(f"b{idx}")
        idx += 1
    for g in plan["graphics"]:
        inputs += ["-c:v", "libvpx-vp9", "-i", P(g["file"])]
        sc = f"scale=iw*{sx}:ih*{sy}," if (W, H) != (1920, 1080) else ""
        fc.append(f"[{idx}:v]fps={fps},{sc}{rgba},setpts=PTS-STARTPTS+{g['source_start']}/TB[q{idx}]")
        ov(f"q{idx}", g["x"], g["y"])
        idx += 1
    pro = plan.get("pro", {})
    kt = pro.get("keyword_text", {})
    for k in kt.get("items", []) if kt.get("enabled") else []:  # animated keyword text (pro preset)
        an = kt["animation"]
        d = k["source_end"] - k["source_start"]
        st = k["source_start"]
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", f"{d:.3f}", "-i", P(k["file"])]
        sc = f"scale=iw*{sx}:ih*{sy}," if (W, H) != (1920, 1080) else ""
        fc.append(
            f"[{idx}:v]{sc}{rgba},fade=t=in:st=0:d={an['fade_in_s']}:alpha=1,"
            f"fade=t=out:st={d - an['fade_out_s']:.3f}:d={an['fade_out_s']}:alpha=1,setpts=PTS-STARTPTS+{st}/TB[k{idx}]"
        )
        o = f"k{idx}o"
        X = int(round(k["x"] * sx))
        Y = int(round(k["y"] * sy))
        sl = an["slide_px"]
        fc.append(
            f"[{cur}][k{idx}]overlay=x='{X}-{sl}*pow(1-min(1,max(0,(t-{st})/{an['fade_in_s'] * 1.6})),3)':y={Y}"
            f":eof_action=pass:enable='between(t,{st},{st + d})'[{o}]"
        )
        cur = o
        idx += 1
    for s in plan["static_layers"]:
        inputs += ["-loop", "1", "-framerate", str(fps), "-t", str(D), "-i", P(s["file"])]
        sc = f"scale={W}:{H}," if (W, H) != (1920, 1080) else ""
        en = "+".join(f"between(t,{a},{b})" for a, b in s["ranges"])
        fc.append(f"[{idx}:v]{sc}{rgba}[s{idx}]")
        ov(f"s{idx}", en=en)
        idx += 1
    n = len(franges)
    # audio on the video clock: shift by the stream start offset, exact 48 kHz
    if a_offset > 0:
        apre = f"adelay=delays={int(round(a_offset * SR))}S:all=1,"
    elif a_offset < 0:
        apre = f"atrim=start_sample={int(round(-a_offset * SR))},"
    else:
        apre = ""
    if not audio_track:
        fc.append(f"[1:a]aresample={SR},asetpts=N/SR/TB,{apre}asetpts=N/SR/TB,apad[afull]")
    au = pro.get("audio", {})
    tr = pro.get("transitions", {})
    dis = tr.get("dissolves", []) if tr.get("enabled") else []
    voice = au.get("enabled") and voice_gain_db is not None and not audio_track
    rd = [int(round(x * fps)) for x in pro.get("camera", {}).get("range", plan["beauty"]["ranges"][0])]
    nd = len(dis)
    fc.append(f"[{cur}]split={n + nd}" + "".join(f"[vs{i}]" for i in range(n + nd)))
    if voice:  # voice chain only on the reading; intro / end card audio stays as recorded
        fc.append(f"[afull]asplit=2[araw][avin]")
        fc.append(
            f"[avin]{voice_chain(au['params'])},atrim=start_sample={voice_lat},asetpts=N/SR/TB,"
            f"volume={voice_gain_db:.2f}dB,alimiter=limit={au['params']['limiter']}:level=false:latency=1,"
            f"asetpts=N/SR/TB,apad[avoice]"
        )
        nr = sum(1 for a, b in franges if not (rd[0] <= a and b <= rd[1]))
        nv = n - nr
        fc.append(f"[araw]asplit={max(nr, 1)}" + "".join(f"[ar{i}]" for i in range(max(nr, 1))))
        fc.append(f"[avoice]asplit={max(nv, 1)}" + "".join(f"[av{i}]" for i in range(max(nv, 1))))
        if nr == 0:
            fc.append("[ar0]anullsink")
        if nv == 0:
            fc.append("[av0]anullsink")
    elif not audio_track:
        fc.append(f"[afull]asplit={n}" + "".join(f"[as{i}]" for i in range(n)))
    xf = (tr.get("audio_micro_crossfade_ms", 0) or 0) / 1000.0 if tr.get("enabled") else 0
    cat = []
    ir = iv = 0
    used = set()
    for i, (a, b) in enumerate(franges):
        s0 = int(round(a * SR / fps))
        s1 = int(round(b * SR / fps))
        dj = [j for j, x in enumerate(dis) if int(round(x["in_source"] * fps)) == a]
        if dj:  # timing-neutral dissolve, built inside the incoming segment (no frame queueing)
            j = dj[0]
            x = dis[j]
            h0 = int(round(x["out_source"] * fps))
            h1 = h0 + int(round(x["duration"] * fps))
            fc.append(f"[vs{i}]trim=start_frame={a}:end_frame={b},setpts=N/({fps}*TB)[vr{i}]")
            fc.append(
                f"[vs{n + j}]trim=start_frame={h0}:end_frame={h1},setpts=N/({fps}*TB),format=yuva420p,"
                f"fade=t=out:st=0:d={x['duration']}:alpha=1[dh{j}]"
            )
            fc.append(f"[vr{i}][dh{j}]overlay=0:0:eof_action=pass,format=yuv420p[vt{i}]")
            used.add(j)
        else:
            fc.append(f"[vs{i}]trim=start_frame={a}:end_frame={b},setpts=N/({fps}*TB)[vt{i}]")
        if voice:
            inr = rd[0] <= a and b <= rd[1]
            lab = f"av{iv}" if inr else f"ar{ir}"
            iv += inr
            ir += not inr
        else:
            lab = f"as{i}"
        if audio_track:
            cat.append(f"[vt{i}]")
            continue
        fx = ""
        if xf and (b - a) / fps > 4 * xf:  # de-click: tiny fades at every cut (timing unchanged)
            fx = f",afade=t=in:d={xf}:curve=qsin,afade=t=out:st={(s1 - s0) / SR - xf:.6f}:d={xf}:curve=qsin"
        fc.append(f"[{lab}]atrim=start_sample={s0}:end_sample={s1},asetpts=PTS-STARTPTS{fx}[at{i}]")
        cat += [f"[vt{i}]", f"[at{i}]"]
    for j in range(nd):
        if j not in used:
            fc.append(f"[vs{n + j}]nullsink")
    if audio_track:
        fc.append("".join(cat) + f"concat=n={n}:v=1:a=0[vout]")
    elif final_peak is None:
        fc.append("".join(cat) + f"concat=n={n}:v=1:a=1[vout][aout]")
    else:  # not in the laptop port: whole-mix true-peak limiter, its measured delay removed, exact length
        limiter, lat = final_peak
        total = sum(int(round(b * SR / fps)) - int(round(a * SR / fps)) for a, b in franges)
        head = f"atrim=start_sample={lat},asetpts=N/SR/TB," if lat else ""
        fc.append("".join(cat) + f"concat=n={n}:v=1:a=1[vout][amix]")
        fc.append(f"[amix]{limiter},{head}apad,atrim=end_sample={total},asetpts=N/SR/TB[aout]")
    return inputs, fc


def voice_chain(p):
    eq = ",".join(f"equalizer=f={e['f']}:t=o:w={e['width']}:g={e['gain']}" for e in p["eq"])
    c = p["compressor"]
    return (
        f"highpass=f={p['highpass_hz']},afftdn=nr={p['noise_reduction_db']}:nf=-40:tn=1,{eq},"
        f"acompressor=threshold={c['threshold_db']}dB:ratio={c['ratio']}:attack={c['attack_ms']}:"
        f"release={c['release_ms']}:makeup={c['makeup_db']}dB"
    )
