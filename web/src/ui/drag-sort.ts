/** Reordering by a drag handle or the arrow keys, shared by SortList and the tag manager. */

export function move<V>(list: V[], from: number, to: number): V[] {
  if (to < 0 || to >= list.length || from === to) return list;
  const next = [...list];
  next.splice(to, 0, next.splice(from, 1)[0]);
  return next;
}

/**
 * Drag by the handle: the item swaps places whenever the pointer crosses a sibling's midpoint.
 * Siblings are the `selector` children of the handle's nearest `[data-sort-container]`, keyed by `data-sort-key`.
 * `ondrag` gets the dragged key, then null when the drag ends.
 */
export function startDrag(
  event: PointerEvent,
  key: string,
  selector: string,
  reorder: (from: number, to: number) => void,
  ondrag: (key: string | null) => void,
) {
  if (event.button !== 0 && event.pointerType === 'mouse') return;
  event.preventDefault();
  const container = (event.currentTarget as HTMLElement).closest('[data-sort-container]') as HTMLElement;
  const scroller = container.closest<HTMLElement>('[data-sort-scroll]');
  ondrag(key);
  const onMove = (e: PointerEvent) => {
    if (e.pointerId !== event.pointerId) return;
    if (!container.isConnected) return onUp();
    const siblings = [...container.querySelectorAll<HTMLElement>(`:scope > ${selector}`)];
    const from = siblings.findIndex((el) => el.dataset.sortKey === key);
    let to = siblings.findIndex((el) => {
      const rect = el.getBoundingClientRect();
      return e.clientY < rect.top + rect.height / 2;
    });
    to = to === -1 ? siblings.length - 1 : to > from ? to - 1 : to;
    if (from !== -1 && to !== from) reorder(from, to);
    const bounds = scroller?.getBoundingClientRect();
    if (e.clientY < (bounds?.top ?? 0) + 60) (scroller ?? window).scrollBy(0, -12);
    else if (e.clientY > (bounds?.bottom ?? window.innerHeight) - 60) (scroller ?? window).scrollBy(0, 12);
  };
  const onUp = () => {
    ondrag(null);
    window.removeEventListener('pointermove', onMove);
    window.removeEventListener('pointerup', onUp);
    window.removeEventListener('pointercancel', onUp);
    window.removeEventListener('blur', onUp);
  };
  window.addEventListener('pointermove', onMove);
  window.addEventListener('pointerup', onUp);
  window.addEventListener('pointercancel', onUp);
  window.addEventListener('blur', onUp);
}

/** ↑ and ↓ on a focused handle move its item by one and keep the focus on the handle. */
export function keyMove(event: KeyboardEvent, index: number, reorder: (from: number, to: number) => void) {
  const step = event.key === 'ArrowUp' ? -1 : event.key === 'ArrowDown' ? 1 : 0;
  if (!step) return;
  event.preventDefault();
  reorder(index, index + step);
  const handle = event.currentTarget as HTMLElement;
  requestAnimationFrame(() => handle.focus());
}
