import { useEffect, useEffectEvent, useRef } from "react";
import { fitGraph, hitNode, labelBudget, makeLayout, nodeTree, zoomAt, type Camera, type GraphPoint, type Point } from "../../lib/wiki/wiki-graph-engine";
import { graphCategory, type WikiGraphEdge, type WikiGraphNode } from "../../lib/wiki/wiki-types";

type Controls = { zoom: (factor: number) => void; fit: () => void; reset: () => void };

export function WikiGraphCanvas({ nodes, edges, selected, hits, focus, onSelect, controls, zoomLabel }: {
  nodes: WikiGraphNode[]; edges: WikiGraphEdge[]; selected?: number; hits: ReadonlySet<number>;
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
    let layout = makeLayout(nodes, edges);
    let ranked = [...layout.points].sort((a, b) => b.degree - a.degree);
    let tree = nodeTree(layout.points);
    let width = 0, height = 0, dpi = 1;
    let camera: Camera = { x: 0, y: 0, scale: 1 };
    let fly: { start: number; from: Camera; to: Camera } | undefined;
    let frame = 0;
    let refit = true;
    let focusId: number | undefined;
    let hovered: number | undefined;
    let lastSelection: number | undefined;
    let pulseStart = -Infinity;
    let hoverStart = -Infinity;
    let palette = readPalette();
    const font = "12px " + (getComputedStyle(el).fontFamily || "sans-serif");
    const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

    function readPalette() {
      const style = getComputedStyle(document.documentElement);
      const color = (name: string) => style.getPropertyValue("--" + name).trim();
      const inks = { concept: color("graph-concept"), space: color("graph-space"),
        decision: color("graph-decision"), review: color("graph-review") };
      return {
        colors: new Map(nodes.map(node => [node.id, inks[graphCategory(node)]])),
        text: color("text-primary"), surface: color("bg-canvas"), line: color("text-tertiary"),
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
      if (refit) camera = fitGraph(layout.points, width, height);
      ctx!.setTransform(dpi, 0, 0, dpi, 0, 0);
      ctx!.clearRect(0, 0, width, height);
      const state = readLabels();
      const zoom = Math.round(camera.scale * 100) + "%";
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
      const patterns = { semantic: [2, 5], relation: [5, 3], wikilink: [] };
      for (const edge of layout.links) {
        const active = priority.has(edge.source.id) || priority.has(edge.target.id);
        if (active) {
          important.add(edge.source.id);
          important.add(edge.target.id);
        }
        const a = project(edge.source), b = project(edge.target);
        if (Math.max(a.x, b.x) < 0 || Math.min(a.x, b.x) > width || Math.max(a.y, b.y) < 0 || Math.min(a.y, b.y) > height) continue;
        const base = edge.kind === "semantic" ? .17 : .38;
        const opacity = active ? .85 : hovered === undefined ? base : .09;
        ctx!.globalAlpha = base + (opacity - base) * highlight;
        ctx!.strokeStyle = edge.relation === "conflicts" ? palette.warning
          : palette.colors.get(edge.source.id) || (edge.kind === "relation" ? palette.relation : palette.line);
        ctx!.lineWidth = active ? 1.5 : 1;
        ctx!.setLineDash(patterns[edge.kind] ?? []);
        ctx!.beginPath();
        ctx!.moveTo(a.x, a.y);
        ctx!.lineTo(b.x, b.y);
        ctx!.stroke();
      }
      ctx!.globalAlpha = 1;
      ctx!.setLineDash([]);
      const budget = labelBudget(camera.scale);
      const labels: { text: string; point: Point; radius: number; weight: number }[] = [];
      ranked.forEach((node, rank) => {
        const point = project(node);
        if (!visible(point)) return;
        const radius = Math.max(3, camera.scale * node.radius);
        const dragged = press?.dragging && press.node === node;
        const key = dragged || node.id === state.selected || node.id === hovered;
        const ink = palette.colors.get(node.id) || palette.accent;
        ctx!.globalAlpha = hovered !== undefined && !key && !important.has(node.id) && !state.hits.has(node.id)
          ? 1 - .68 * highlight : 1;
        ctx!.beginPath();
        ctx!.arc(point.x, point.y, radius, 0, Math.PI * 2);
        ctx!.fillStyle = ink;
        ctx!.fill();
        if (key || state.hits.has(node.id) || node.has_conflict) {
          ctx!.strokeStyle = node.has_conflict ? palette.warning : key ? ink : palette.text;
          ctx!.beginPath();
          ctx!.arc(point.x, point.y, radius + 3, 0, Math.PI * 2);
          ctx!.lineWidth = 2;
          ctx!.stroke();
        }
        if (node.id === state.selected && pulse < 1) {
          ctx!.globalAlpha = .6 * (1 - pulse);
          ctx!.beginPath();
          ctx!.arc(point.x, point.y, (radius + 3) * (1 + .85 * (1 - (1 - pulse) ** 3)), 0, Math.PI * 2);
          ctx!.stroke();
        }
        if (key || state.hits.has(node.id) || important.has(node.id) || (hovered === undefined && rank < budget)) labels.push({
          text: node.title.length > 24 ? node.title.slice(0, 24) + "…" : node.title,
          point, radius, weight: key ? 3 : state.hits.has(node.id) ? 2 : important.has(node.id) ? 1 : 0,
        });
      });
      ctx!.globalAlpha = 1;
      const occupied = new Set<string>();
      ctx!.font = font;
      ctx!.textBaseline = "middle";
      labels.sort((a, b) => b.weight - a.weight);
      for (const label of labels) {
        const right = label.point.x + label.radius + 4, y = label.point.y;
        const length = ctx!.measureText(label.text).width;
        const x = label.weight === 3 && right + length > width
          ? Math.max(0, label.point.x - label.radius - 4 - length) : right;
        const cells: string[] = [];
        for (let col = Math.floor(x / 25); col <= Math.floor((x + length) / 25); col++) {
          for (let row = Math.floor((y - 7) / 14); row <= Math.floor((y + 7) / 14); row++) cells.push(col + ":" + row);
        }
        if (label.weight < 3 && (cells.some((cell) => occupied.has(cell)) || x + length > width)) continue;
        cells.forEach((cell) => occupied.add(cell));
        ctx!.strokeStyle = palette.surface;
        ctx!.lineWidth = 3;
        ctx!.strokeText(label.text, x, y);
        ctx!.fillStyle = palette.text;
        ctx!.fillText(label.text, x, y);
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
      const scale = Math.max(1, camera.scale);
      flyTo({ x: width / 2 - node.x * scale, y: height / 2 - node.y * scale, scale }, id);
    }
    function resize() {
      const rect = el.getBoundingClientRect();
      if (!refit) camera = { ...camera, x: camera.x + (rect.width - width) / 2, y: camera.y + (rect.height - height) / 2 };
      width = rect.width;
      height = rect.height;
      dpi = window.devicePixelRatio || 1;
      el.width = Math.round(width * dpi);
      el.height = Math.round(height * dpi);
      schedule();
    }
    const resizeObserver = new ResizeObserver(resize);
    resizeObserver.observe(el);
    const theme = new MutationObserver(() => { palette = readPalette(); schedule(); });
    theme.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    resize();
    if (layout.points.length <= 120) {
      layout.simulation.tick(24);
      tree = nodeTree(layout.points);
      camera = fitGraph(layout.points, width, height);
    }
    engine.current = { draw: schedule, focus: focusNode };
    controls.current = {
      zoom: (factor) => {
        const center = { x: width / 2, y: height / 2 };
        flyTo(zoomAt(camera, center, center, factor));
      },
      fit: () => flyTo(fitGraph(layout.points, width, height)),
      reset: () => {
        layout = makeLayout(nodes, edges);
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
      const node = hitNode(tree, world(point), camera.scale, touch);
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
          const next = hitNode(tree, world(point), camera.scale, false)?.id;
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
      el.removeEventListener("pointerdown", down);
      el.removeEventListener("pointermove", move);
      el.removeEventListener("pointerup", end);
      el.removeEventListener("pointercancel", end);
      el.removeEventListener("lostpointercapture", end);
      el.removeEventListener("pointerleave", leave);
      el.removeEventListener("wheel", wheel);
      controls.current = engine.current = null;
    };
  }, [nodes, edges, controls, zoomLabel]);

  useEffect(() => { if (focus !== undefined) engine.current?.focus(focus); }, [focus, nodes, edges]);
  useEffect(() => { engine.current?.draw(); }, [selected, hits]);

  return <canvas ref={canvas} className="wiki-graph-canvas" aria-label="知识图谱，键盘可使用上方搜索和节点列表" />;
}
