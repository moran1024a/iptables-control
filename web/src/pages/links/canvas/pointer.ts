// Pointer gestures of the topology editor: dragging a card and drawing a wire.
import { addressesOf, HEAD_HEIGHT, ROW_HEIGHT, type Box, type Catalog } from '$lib/topology/model';
import type { Graph, VertexId } from '$lib/types';

type World = { x: number; y: number };

/** The parts of the viewport a gesture needs. */
interface Canvas {
  toWorld(clientX: number, clientY: number): World;
  edgePan(clientX: number, clientY: number): { dx: number; dy: number };
}

interface Gesture {
  /** Pixels the pointer must travel before the gesture starts. */
  threshold: number;
  /** Also cancel when the window loses focus. */
  cancelOnBlur?: boolean;
  /** The world point under the pointer, after every move and while the camera scrolls at an edge. */
  move: (at: World) => void;
  /** `released` is false when cancelled; `at` reads the final world point, null if the gesture never started. */
  end: (released: boolean, at: (() => World) | null) => void;
}

/** Follow the pointer pressed in `event` until release; returns a function that cancels the gesture. */
export function follow(canvas: Canvas, event: PointerEvent, gesture: Gesture): () => void {
  const origin = { x: event.clientX, y: event.clientY };
  let pointer = origin;
  let moved = false;
  let frame = 0;
  const at = () => canvas.toWorld(pointer.x, pointer.y);
  // Near an edge the camera scrolls and the gesture keeps following the pointer.
  const tick = () => {
    const { dx, dy } = canvas.edgePan(pointer.x, pointer.y);
    if (dx || dy) gesture.move(at());
    frame = requestAnimationFrame(tick);
  };
  const move = (e: PointerEvent) => {
    pointer = { x: e.clientX, y: e.clientY };
    if (!moved && Math.hypot(pointer.x - origin.x, pointer.y - origin.y) < gesture.threshold) return;
    if (!moved) frame = requestAnimationFrame(tick);
    moved = true;
    gesture.move(at());
  };
  const finish = (released: boolean) => {
    cancelAnimationFrame(frame);
    window.removeEventListener('pointermove', move);
    window.removeEventListener('pointerup', up);
    window.removeEventListener('pointercancel', cancel);
    if (gesture.cancelOnBlur) window.removeEventListener('blur', cancel);
    gesture.end(released, moved ? at : null);
  };
  const up = () => finish(true);
  const cancel = () => finish(false);
  window.addEventListener('pointermove', move);
  window.addEventListener('pointerup', up);
  window.addEventListener('pointercancel', cancel);
  if (gesture.cancelOnBlur) window.addEventListener('blur', cancel);
  return cancel;
}

/** Card and IP row under a world point; later cards lie on top. */
export function cardAt(graph: Graph, boxes: Map<VertexId, Box>, cat: Catalog, x: number, y: number): { id: VertexId; address: string | null } | null {
  for (const v of [...graph.vertices].reverse()) {
    const box = boxes.get(v.id)!;
    if (x < box.x - 10 || x > box.x + box.width + 4 || y < box.y || y > box.y + box.height) continue;
    const row = Math.floor((y - box.y - HEAD_HEIGHT) / ROW_HEIGHT);
    return { id: v.id, address: (row >= 0 && addressesOf(graph, v, cat)[row]?.id) || null };
  }
  return null;
}
