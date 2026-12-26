import { tr } from "../../i18n/index.ts";
import { APPEARANCE_ATTRIBUTES } from "../../lib/theme";
import { useEffect, useEffectEvent, useRef } from "react";
import { fitGraph, hitNode, labelBudget, makeLayout, nodeTree, zoomAt, type Camera, type GraphPoint, type Point } from "../../lib/wiki/wiki-graph-engine";
import { graphCategory, type WikiGraphEdge, type WikiGraphNode } from "../../lib/wiki/wiki-types";

type Controls = { zoom: (factor: number) => void; fit: () => void; reset: () => void };

export function WikiGraphCanvas({ root, nodes, edges, selected, hits, focus, onSelect, controls, zoomLabel }: {
  root?: number; nodes: WikiGraphNode[]; edges: WikiGraphEdge[]; selected?: number; hits: ReadonlySet<number>;
  focus?: number; onSelect: (id?: number) => void;
  controls: React.RefObject<Controls | null>;
  zoomLabel: React.RefObject<HTMLSpanElement | null>;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const engine = useRef<{ draw: () => void; focus: (id: number) => void } | null>(null);
  const readLabels = useEffectEvent(() => ({ selected, hits }));
  const select = useEffectEvent(onSelect);

  useEffect(() => {
    const el = canvas.current!;
    const ctx = el.getContext("2d");
    if (!ctx) return;
    const createLayout = () => makeLayout(nodes, edges, { width: el.clientWidth, height: el.clientHeight, root });
    let layout = createLayout();
    let ranked = [...layout.points].sort((a, b) => b.degree - a.degree);
    let tree = nodeTree(layout.points);
    let width = 0, height = 0, dpi = 1;
    let camera: Camera = { x: 0, y: 0, scale: 1 };
    let fly: { start: number; from: Camera; to: Camera } | undefined;
    let frame = 0;
    let refit = true;
    let fittedScale = 1;
    let focusId: number | undefined;
    let hovered: number | undefined;
    let lastSelection: number | undefined;
    let pulseStart = -Infinity;
    let hoverStart = -Infinity;
    let palette = readPalette();
    let font = readFont();
    // All glyphs use a 24-unit view box. Cache paths across animation frames.
    const glyphs = {
      concept: new Path2D("M2 6q3 -3 6 0t6 0t7 0 M2 12q3 -3 6 0t6 0t7 0 M2 18q3 -3 6 0t6 0t7 0"),
      space: new Path2D("M2 7l10 -5 10 5 -10 5Z M2 12l10 5 10 -5 M2 17l10 5 10 -5"),
      review: new Path2D("M3 11a9 9 0 1 1 2 7 M2 4v7h6 M12 7v5l4 2"),
      decision: new Path2D("M12 6q-4 -3 -10 -2v15q6 -1 10 2 4 -3 10 -2V4q-6 -1 -10 2v15"),
      pulse: new Path2D("M2 12h5l3 -10 5 20 3 -10h4"),
      boxes: new Path2D("M7 8l5 -3 5 3 -5 3Z M7 8v6l5 3 5 -3V8 M12 11v6 M7 12l-5 3 5 3 5 -3 M17 12l5 3 -5 3 -5 -3 M2 15v4l5 3 5 -3 5 3 5 -3v-4 M7 18v4 M17 18v4"),
      network: new Path2D("M5 10a2.5 2.5 0 1 1 0 5a2.5 2.5 0 1 1 0 -5 M14 2a2.5 2.5 0 1 1 0 5a2.5 2.5 0 1 1 0 -5 M19 9a2.5 2.5 0 1 1 0 5a2.5 2.5 0 1 1 0 -5 M11 17a2.5 2.5 0 1 1 0 5a2.5 2.5 0 1 1 0 -5 M7 11l5 -5 M8 12h8 M18 14l-5 4"),
      palette: new Path2D("M12 22a10 10 0 1 1 10 -10q0 4 -5 4h-3q-2 0 -1 2q2 4 -1 4 M7 10h1 M11 7h1 M16 9h1 M6 14h1"),
    };
    const glyphById = new Map(nodes.map(node => [node.id, /色|palette/i.test(node.title) ? glyphs.palette
      : /动效|节奏|activity/i.test(node.title) ? glyphs.pulse
      : /图谱|网络|graph/i.test(node.title) ? glyphs.network
      : /组件|模块|module/i.test(node.title) ? glyphs.boxes : glyphs[graphCategory(node)]]));
    const displayRadii = new Map<number, number>();
    function fit() {
      const result = fitGraph(layout.points, Math.max(1, width - 28), Math.max(1, height - 30));
      fittedScale = result.scale;
      return { ...result, x: result.x + 14, y: result.y + 5 };
    }
    const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

    function readFont() {
      return getComputedStyle(el).fontFamily || "sans-serif";
    }

    function readPalette() {
      const style = getComputedStyle(document.documentElement);
      const color = (name: string) => style.getPropertyValue("--" + name).trim();
      const inks = { concept: color("graph-concept"), space: color("graph-space"),
        decision: color("graph-decision"), review: color("graph-review") };
      return {
        colors: new Map(nodes.map(node => [node.id, inks[graphCategory(node)]])),
        dim: color("text-secondary"), text: color("text-body"), surface: color("bg-canvas"), line: color("text-tertiary"),
        accent: color("accent-primary"), relation: color("domain-work"), warning: color("status-warn"),
      };
    }
    const pointer = new Map<number, Point>();
    let press: { id: number; origin: Point; node?: GraphPoint; moved: boolean; dragging: boolean } | undefined;
    let hold: number | undefined;
    let velocity: Point = { x: 0, y: 0 };
    let lastMove = 0;
    let glideUntil = 0;

    function draw() {
      if (!width || !height) return;
      if (refit) camera = fit();
      ctx!.setTransform(dpi, 0, 0, dpi, 0, 0);
      ctx!.clearRect(0, 0, width, height);
      const state = readLabels();
      const zoom = Math.round(camera.scale / fittedScale * 100) + "%";
      if (zoomLabel.current && zoomLabel.current.textContent !== zoom) zoomLabel.current.textContent = zoom;
      const now = performance.now();
      if (lastSelection !== state.selected) {
        lastSelection = state.selected;
        pulseStart = state.selected === undefined || reducedMotion.matches ? -Infinity : now;
      }
      const pulse = reducedMotion.matches ? 1 : Math.min(1, (now - pulseStart) / 420);
      const highlight = reducedMotion.matches ? 1 : Math.min(1, (now - hoverStart) / 160);
      if (pulse < 1 || highlight < 1) schedule();
      // A hover traces one neighborhood only; selection and search retain their own outlines.
      const priority = hovered !== undefined ? new Set([hovered]) : new Set(state.hits);
      if (hovered === undefined && state.selected !== undefined) priority.add(state.selected);
      const project = (point: Point) => ({ x: point.x * camera.scale + camera.x, y: point.y * camera.scale + camera.y });
      const visible = (point: Point) => point.x > -24 && point.x < width + 24 && point.y > -24 && point.y < height + 24;
      const important = new Set(priority);
      const patterns = { semantic: [3, 5], relation: [6, 4], wikilink: [] };
      const phone = width < 520;
      const dense = nodes.length > 90;
      for (const edge of layout.links) {
        const active = priority.has(edge.source.id) || priority.has(edge.target.id);
        if (active) {
          important.add(edge.source.id);
          important.add(edge.target.id);
        }
        const a = project(edge.source), b = project(edge.target);
        if (Math.max(a.x, b.x) < 0 || Math.min(a.x, b.x) > width || Math.max(a.y, b.y) < 0 || Math.min(a.y, b.y) > height) continue;
        const base = dense ? .18 : edge.kind === "semantic" ? .34 : .42;
        const opacity = active ? .85 : hovered === undefined ? base : .09;
        ctx!.globalAlpha = base + (opacity - base) * highlight;
        ctx!.strokeStyle = edge.relation === "conflicts" ? palette.warning
          : palette.colors.get(priority.has(edge.source.id) ? edge.target.id : edge.source.id) || (edge.kind === "relation" ? palette.relation : palette.line);
        ctx!.lineWidth = active ? (phone ? 1.5 : 1.9) : 1.2;
        ctx!.setLineDash(patterns[edge.kind] ?? []);
        ctx!.beginPath();
        ctx!.moveTo(a.x, a.y);
        if (dense) ctx!.lineTo(b.x, b.y);
        else ctx!.quadraticCurveTo((a.x + b.x) / 2 - (b.y - a.y) * .08,
          (a.y + b.y) / 2 + (b.x - a.x) * .08, b.x, b.y);
        ctx!.stroke();
      }
      ctx!.globalAlpha = 1;
      ctx!.setLineDash([]);
      const budget = dense ? labelBudget(camera.scale) : phone ? 22 : 48;
      const labels: { text: string; point: Point; radius: number; weight: number; major: boolean; selected: boolean }[] = [];
      displayRadii.clear();
      ranked.forEach((node, rank) => {
        const point = project(node);
        if (!visible(point)) return;
        const dragged = press?.dragging && press.node === node;
        const selected = node.id === state.selected;
        const key = dragged || selected || node.id === hovered;
        const major = selected || (!dense && (important.has(node.id) || node.pinned || (node.degree >= 4 && rank < 8)));
        const radius = selected ? (phone ? 20 : 27) : major ? (phone ? 12 : 17)
          : Math.max(3, Math.min(phone ? 5 : 7, camera.scale * node.radius));
        displayRadii.set(node.id, radius);
        const ink = palette.colors.get(node.id) || palette.accent;
        const alpha = hovered !== undefined && !key && !important.has(node.id) && !state.hits.has(node.id)
          ? 1 - .68 * highlight : 1;
        ctx!.globalAlpha = alpha;
        ctx!.beginPath();
        ctx!.arc(point.x, point.y, radius, 0, Math.PI * 2);
        ctx!.fillStyle = selected ? palette.accent : major ? palette.surface : ink;
        ctx!.fill();
        ctx!.strokeStyle = major ? ink : palette.surface;
        ctx!.lineWidth = 1.4;
        ctx!.stroke();
        if (!dense) {
          ctx!.globalAlpha = alpha * .13;
          ctx!.fillStyle = ink;
          ctx!.beginPath();
          const halo = radius + (selected ? 13 : major ? 6 : 4);
          ctx!.ellipse(point.x, point.y, halo, halo, 0, 0, Math.PI * 2);
          ctx!.fill();
        }
        if (major) {
          ctx!.save();
          ctx!.globalAlpha = alpha;
          ctx!.translate(point.x, point.y);
          ctx!.scale(radius / 21, radius / 21);
          ctx!.translate(-12, -12);
          ctx!.strokeStyle = selected ? palette.surface : ink;
          ctx!.lineWidth = 2;
          ctx!.lineJoin = ctx!.lineCap = "round";
          ctx!.stroke(glyphById.get(node.id)!);
          ctx!.restore();
        }
        ctx!.globalAlpha = alpha;
        if (key || state.hits.has(node.id) || node.has_conflict) {
          ctx!.strokeStyle = node.has_conflict ? palette.warning : key ? ink : palette.text;
          ctx!.beginPath();
          ctx!.arc(point.x, point.y, radius + (selected ? 7 : 3), 0, Math.PI * 2);
          ctx!.lineWidth = 1.4;
          ctx!.stroke();
        }
        if (selected && pulse < 1) {
          ctx!.globalAlpha = .6 * (1 - pulse);
          ctx!.beginPath();
          ctx!.arc(point.x, point.y, (radius + 3) * (1 + .85 * (1 - (1 - pulse) ** 3)), 0, Math.PI * 2);
          ctx!.stroke();
        }
        if (key || state.hits.has(node.id) || important.has(node.id) || (hovered === undefined && rank < budget)) labels.push({
          text: node.title.length > 24 ? node.title.slice(0, 24) + "…" : node.title,
          point, radius, selected, major, weight: key ? 3 : state.hits.has(node.id) ? 2 : major ? 1 : 0,
        });
      });
      ctx!.globalAlpha = 1;
      const occupied = new Set<string>();
      if (!dense) for (const node of ranked) {
        const radius = displayRadii.get(node.id);
        if (!radius) continue;
        const { x, y } = project(node);
        for (let col = Math.floor((x - radius) / 12); col <= Math.floor((x + radius) / 12); col++) {
          for (let row = Math.floor((y - radius) / 9); row <= Math.floor((y + radius) / 9); row++) occupied.add(col + ":" + row);
        }
      }
      ctx!.textBaseline = "middle";
      ctx!.lineJoin = "round";
      labels.sort((a, b) => b.weight - a.weight);
      for (const label of labels) {
        const size = label.selected ? (phone ? 15 : 18) : label.major ? (phone ? 12 : 15) : phone ? 11 : 13;
        ctx!.font = `${label.major ? 600 : 500} ${size}px ${font}`;
        const length = Math.min(Math.max(1, width - 4), ctx!.measureText(label.text).width);
        const x = Math.max(2, Math.min(width - length - 2, label.point.x - length / 2));
        const y = label.point.y + (label.point.y + label.radius + 28 > height ? -1 : 1) *
          (label.radius + (label.selected ? 22 : label.major ? 17 : 16));
        const cells: string[] = [];
        for (let col = Math.floor(x / 12); col <= Math.floor((x + length) / 12); col++) {
          for (let row = Math.floor((y - size / 2) / 9); row <= Math.floor((y + size / 2) / 9); row++) cells.push(col + ":" + row);
        }
        if (label.weight < 3 && cells.some(cell => occupied.has(cell))) continue;
        cells.forEach(cell => occupied.add(cell));
        ctx!.strokeStyle = palette.surface;
        ctx!.lineWidth = phone ? 4 : 5;
        ctx!.strokeText(label.text, x, y, length);
        ctx!.fillStyle = label.selected ? palette.accent : label.major ? palette.text : palette.dim;
        ctx!.fillText(label.text, x, y, length);
      }
    }
    function loop(now: number) {
      frame = 0;
      if (layout.simulation.alpha() >= layout.simulation.alphaMin() || press?.dragging) {
        // Under reduced motion run physics in bounded batches, painting only the settled layout.
        const settle = reducedMotion.matches && !press && !pointer.size;
        const deadline = performance.now() + 8;
        do {
          layout.simulation.tick();
        } while (settle && layout.simulation.alpha() >= layout.simulation.alphaMin() && performance.now() < deadline);
        if (settle && layout.simulation.alpha() >= layout.simulation.alphaMin()) {
          schedule();
          return;
        }
        tree = nodeTree(layout.points);
        if (layout.simulation.alpha() >= layout.simulation.alphaMin() || press?.dragging) schedule();
      }
      if (fly) {
        const focused = focusId === undefined ? undefined : layout.byId.get(focusId);
        if (focused) {
          fly.to.x = width / 2 - focused.x * fly.to.scale;
          fly.to.y = height / 2 - focused.y * fly.to.scale;
        }
        const progress = reducedMotion.matches ? 1 : Math.max(0, Math.min(1, (now - fly.start) / 200));
        const t = 1 - (1 - progress) ** 3;
        const { from, to } = fly;
        camera = { x: from.x + (to.x - from.x) * t, y: from.y + (to.y - from.y) * t, scale: from.scale + (to.scale - from.scale) * t };
        if (progress === 1) fly = undefined;
        else schedule();
      }
      if (!reducedMotion.matches && glideUntil > now) {
        const t = (glideUntil - now) / 180;
        camera = { ...camera, x: camera.x + velocity.x * t, y: camera.y + velocity.y * t };
        schedule();
      }
      draw();
    }
    function schedule() {
      if (!frame) frame = requestAnimationFrame(loop);
    }
    function flyTo(to: Camera, id?: number) {
      focusId = id;
      refit = false;
      fly = { start: performance.now(), from: camera, to };
      schedule();
    }
    function focusNode(id: number) {
      const node = layout.byId.get(id);
      if (!node) return;
      const scale = camera.scale;
      flyTo({ x: width / 2 - node.x * scale, y: height / 2 - node.y * scale, scale }, id);
    }
    function resize() {
      const rect = el.getBoundingClientRect();
      if (width && (width !== rect.width || height !== rect.height) && nodes.length <= 90 && !pointer.size) {
        layout = createLayout();
        layout.simulation.tick(24);
        tree = nodeTree(layout.points);
        ranked = [...layout.points].sort((a, b) => b.degree - a.degree);
        if (!fly) refit = true;
      }
      if (!refit) camera = { ...camera, x: camera.x + (rect.width - width) / 2, y: camera.y + (rect.height - height) / 2 };
      width = rect.width;
      height = rect.height;
      dpi = window.devicePixelRatio || 1;
      // Setting even an unchanged backing size clears the bitmap, causing a
      // blank frame while a synchronized snapshot is settling.
      const pixelsX = Math.round(width * dpi), pixelsY = Math.round(height * dpi);
      if (el.width !== pixelsX) el.width = pixelsX;
      if (el.height !== pixelsY) el.height = pixelsY;
      schedule();
    }
    const resizeObserver = new ResizeObserver(resize);
    resizeObserver.observe(el);
    const theme = new MutationObserver(() => {
      palette = readPalette();
      font = readFont();
      schedule();
    });
    theme.observe(document.documentElement, { attributes: true, attributeFilter: APPEARANCE_ATTRIBUTES });
    document.fonts.addEventListener("loadingdone", schedule);
    resize();
    if (layout.points.length <= 120) {
      layout.simulation.tick(24);
      tree = nodeTree(layout.points);
      camera = fit();
    }
    engine.current = { draw: schedule, focus: focusNode };
    controls.current = {
      zoom: (factor) => {
        const center = { x: width / 2, y: height / 2 };
        flyTo(zoomAt(camera, center, center, factor));
      },
      fit: () => flyTo(fit()),
      reset: () => {
        layout = createLayout();
        ranked = [...layout.points].sort((a, b) => b.degree - a.degree);
        tree = nodeTree(layout.points);
        fly = undefined;
        refit = true;
        schedule();
      },
    };

    function local(event: PointerEvent | WheelEvent): Point {
      const rect = el.getBoundingClientRect();
      return { x: event.clientX - rect.left, y: event.clientY - rect.top };
    }
    const world = (point: Point) => ({ x: (point.x - camera.x) / camera.scale, y: (point.y - camera.y) / camera.scale });
    function unpin() {
      window.clearTimeout(hold);
      if (press?.dragging && press.node) {
        press.node.fx = press.node.fy = null;
        layout.simulation.alphaTarget(0);
      }
    }
    function down(event: PointerEvent) {
      if (event.button !== 0) return;
      refit = false;
      fly = undefined;
      glideUntil = 0;
      velocity = { x: 0, y: 0 };
      const point = local(event);
      pointer.set(event.pointerId, point);
      el.setPointerCapture(event.pointerId);
      if (pointer.size > 1) {
        unpin();
        press = undefined;
        return;
      }
      const touch = event.pointerType === "touch";
      const node = hitNode(tree, world(point), camera.scale, touch, displayRadii);
      press = { id: event.pointerId, origin: point, node, moved: false, dragging: false };
      if (touch && node) hold = window.setTimeout(() => {
        if (!press || press.moved || pointer.size !== 1) return;
        press.dragging = true;
        node.fx = node.x;
        node.fy = node.y;
        layout.simulation.alpha(Math.max(.25, layout.simulation.alpha())).alphaTarget(.25);
        schedule();
      }, 260);
    }
    const middle = (a: Point, b: Point) => ({ x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 });
    const distance = (a: Point, b: Point) => Math.hypot(a.x - b.x, a.y - b.y);
    function move(event: PointerEvent) {
      const point = local(event);
      const previous = pointer.get(event.pointerId);
      if (!previous) {
        if (event.pointerType === "mouse") {
          const next = hitNode(tree, world(point), camera.scale, false, displayRadii)?.id;
          if (next !== hovered) {
            hovered = next;
            hoverStart = performance.now();
            el.style.cursor = hovered === undefined ? "" : "pointer";
            schedule();
          }
        }
        return;
      }
      const other = [...pointer].find(([id]) => id !== event.pointerId)?.[1];
      pointer.set(event.pointerId, point);
      if (other && pointer.size === 2) {
        camera = zoomAt(camera, middle(previous, other), middle(point, other), distance(point, other) / Math.max(1, distance(previous, other)));
      } else if (!other && press?.id === event.pointerId) {
        // A multi-pointer gesture clears press until the next fresh pointerdown.
        if (!press.moved && distance(point, press.origin) > 6) {
          press.moved = true;
          window.clearTimeout(hold);
          if (press.node && event.pointerType !== "touch") press.dragging = true;
        }
        if (press.dragging && press.node) {
          const target = world(point);
          press.node.fx = target.x;
          press.node.fy = target.y;
          layout.simulation.alpha(Math.max(.25, layout.simulation.alpha())).alphaTarget(.25);
        } else if (press.moved) {
          const dx = point.x - previous.x, dy = point.y - previous.y;
          camera = { ...camera, x: camera.x + dx, y: camera.y + dy };
          velocity = { x: Math.max(-9, Math.min(9, dx)), y: Math.max(-9, Math.min(9, dy)) };
          lastMove = performance.now();
        }
      }
      schedule();
    }
    function end(event: PointerEvent) {
      if (!pointer.delete(event.pointerId)) return;
      const up = event.type === "pointerup";
      if (up && press?.id === event.pointerId && !press.moved && !press.dragging) select(press.node?.id);
      if (up && event.pointerType === "touch" && press?.moved && !press.dragging &&
        !reducedMotion.matches && performance.now() - lastMove < 55) glideUntil = performance.now() + 180;
      unpin();
      press = undefined;
      schedule();
    }
    function wheel(event: WheelEvent) {
      event.preventDefault();
      refit = false;
      fly = undefined;
      const point = local(event);
      const step = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? height : 1;
      camera = zoomAt(camera, point, point, Math.exp(-event.deltaY * step * .0015));
      schedule();
    }
    function leave() { hovered = undefined; el.style.cursor = ""; schedule(); }
    el.addEventListener("pointerdown", down);
    el.addEventListener("pointermove", move);
    el.addEventListener("pointerup", end);
    el.addEventListener("pointercancel", end);
    el.addEventListener("lostpointercapture", end);
    el.addEventListener("pointerleave", leave);
    el.addEventListener("wheel", wheel, { passive: false });
    return () => {
      unpin();
      cancelAnimationFrame(frame);
      resizeObserver.disconnect();
      theme.disconnect();
      document.fonts.removeEventListener("loadingdone", schedule);
      el.removeEventListener("pointerdown", down);
      el.removeEventListener("pointermove", move);
      el.removeEventListener("pointerup", end);
      el.removeEventListener("pointercancel", end);
      el.removeEventListener("lostpointercapture", end);
      el.removeEventListener("pointerleave", leave);
      el.removeEventListener("wheel", wheel);
      controls.current = engine.current = null;
    };
  }, [nodes, edges, root, controls, zoomLabel]);

  useEffect(() => {
    if (focus !== undefined && (focus !== root || nodes.length > 90)) engine.current?.focus(focus);
  }, [focus, root, nodes, edges]);
  useEffect(() => { engine.current?.draw(); }, [selected, hits]);

  return <canvas ref={canvas} className="wiki-graph-canvas" aria-label={tr("知识图谱，键盘可使用上方搜索和节点列表")} />;
}
