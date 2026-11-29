// Read the latest label layout sent by the Maps renderer in the page's world.
// The native worker and its message stream otherwise remain in use as usual.
(() => {
  if (typeof window.Worker !== 'function') return;
  let frame = null;
  document.addEventListener('maps-sweep-pin-frame', () => {
    const root = document.documentElement;
    if (!root) return;
    root.setAttribute('data-maps-sweep-pin-observer', 'ready');
    if (!frame) return;
    let binary = '';
    for (let start = 0; start < frame.length; start += 8192) {
      binary += String.fromCharCode(...frame.subarray(start, start + 8192));
    }
    root.setAttribute('data-maps-sweep-pin-frame', btoa(binary));
  });

  window.Worker = new Proxy(window.Worker, {
    construct(target, args, newTarget) {
      const worker = Reflect.construct(target, args, newTarget);
      worker.addEventListener('message', ({data}) => {
        if (data?.command !== 10) return;
        const bytes = data.payload instanceof Uint8Array ? data.payload :
          data.payload instanceof ArrayBuffer ? new Uint8Array(data.payload) : null;
        // The observed label-layout frame starts with protobuf field 42.
        if (bytes && bytes.length <= 2 * 1024 * 1024 && bytes[0] === 0xd2 && bytes[1] === 0x02) {
          frame = bytes.slice();
        }
      });
      return worker;
    }
  });
})();
