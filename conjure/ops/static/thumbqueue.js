// The order rendered thumbnails are drawn in (docs/specs/ops.md §7.4), after PhotoBrowser's src/queue.rs.
// The grid says which cards are on screen every time the view moves, and the worker always takes the most
// urgent card nobody has started: what is on screen, then a page below, then a page above, nearest first;
// then, while nothing more urgent waits, further out, two below for each one above (scrolling mostly goes
// down), up to a limit. Pure bookkeeping over list positions, so it is unit tested
// (tests/js/thumbqueue.test.js).

// The positions worth drawing while `[start, end)` is on screen, most urgent first: those, then up to `page`
// below, then up to `page` above, nearest first.
export function priorityOrder(count, start, end, page) {
  end = Math.min(end, count); start = Math.min(start, end);
  const out = [];
  for (let i = start; i < end; i++) out.push(i);
  for (let i = end; i < Math.min(count, end + page); i++) out.push(i);
  for (let i = start - 1; i >= Math.max(0, start - page); i--) out.push(i);
  return out;
}

// The positions after `priorityOrder`'s, further and further out, two below for each above. With the urgent
// ones there are at most `limit`; when one end of the list is reached the other gets the rest.
export function readAhead(count, start, end, page, limit) {
  end = Math.min(end, count); start = Math.min(start, end);
  const firstUrgent = Math.max(0, start - page);
  let below = Math.min(count, end + page), above = firstUrgent - 1;
  const urgent = below - firstUrgent, out = [];
  for (let turn = 0; out.length < limit - urgent; turn++) {
    const up = turn % 3 === 2;
    if (up && above >= 0) out.push(above--);
    else if (below < count) out.push(below++);
    else if (above >= 0) out.push(above--);
    else break;
  }
  return out;
}

// Jobs keyed by asset id. `setOrder` replaces what is waiting (ids no longer listed are not worked on);
// `claim` hands out each id at most once until `release`. `done` marks ids already drawn or stored.
export class ThumbQueue {
  constructor() { this.order = []; this.state = new Map(); }   // id → "busy" | "done" | "failed"
  setOrder(ids) { this.order = ids.filter((id) => !this.state.has(id)); }
  claim() {
    while (this.order.length) {
      const id = this.order.shift();
      if (this.state.has(id)) continue;
      this.state.set(id, "busy");
      return id;
    }
    return null;
  }
  finish(id, ok) { this.state.set(id, ok ? "done" : "failed"); }
  markDone(id) { if (!this.state.has(id)) this.state.set(id, "done"); }
  failed(id) { return this.state.get(id) === "failed"; }
  release(id) { this.state.delete(id); }
}
