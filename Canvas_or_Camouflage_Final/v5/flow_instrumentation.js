  // Local-realm object identity only. No pixel contents, hashes, paths, or URL strings are emitted.
  const origins = new WeakMap();
  const objectUrls = new Map();
  let nextFlow = 0;
  const isObject = v => v !== null && (typeof v === "object" || typeof v === "function");
  const sourceOf = (value) => {
    if (!isObject(value)) return undefined;
    const exact = origins.get(value);
    return exact || (ArrayBuffer.isView(value) ? origins.get(value.buffer) : undefined);
  };
  const flow = (info, operation, extra = {}) => {
    if (info) observe("canvas_flow", info.canvas, {
      flow_source_id: info.id, flow_operation: operation, source_api: info.api,
      data_stage: info.stage, ...extra,
    });
  };
  const tag = (value, canvas, api, stage) => {
    if (!isObject(value)) return;
    const info = {canvas, api, stage, id: ++nextFlow};
    origins.set(value, info);
    flow(info, "readback");
    return info;
  };
  const sideEffect = (promise, callback) => {
    // Return the native promise to the caller. Consume the side observer's rejection.
    void promise.then(value => { try { callback(value); } catch {} }, () => {});
  };
  const after = (owner, name, effect) => {
    const descriptor = Object.getOwnPropertyDescriptor(owner, name);
    if (typeof descriptor?.value !== "function") return;
    const original = descriptor.value;
    const wrapped = { [name](...args) {
      const result = apply(original, this, args);
      try { effect(this, args, result); } catch {}
      return result;
    } }[name];
    Object.defineProperty(wrapped, "length", {value: original.length});
    Object.defineProperty(owner, name, {...descriptor, value: wrapped});
  };
  after(context, "getImageData", (ctx, _, result) => {
    const info = tag(result, ctx.canvas, "getImageData", "raw_image");
    origins.set(result.data, info);
    origins.set(result.data.buffer, info);
  });
  const blobDescriptor = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, "toBlob");
  const blobNative = blobDescriptor.value;
  const trackedBlob = { toBlob(callback, ...args) {
    if (typeof callback !== "function") return apply(blobNative, this, [callback, ...args]);
    const canvas = this;
    return apply(blobNative, canvas, [function(blob) {
      try { tag(blob, canvas, "toBlob", "encoded_image"); } catch {}
      return apply(callback, this, arguments);
    }, ...args]);
  } }.toBlob;
  Object.defineProperty(trackedBlob, "length", {value: blobNative.length});
  Object.defineProperty(HTMLCanvasElement.prototype, "toBlob", {...blobDescriptor, value: trackedBlob});
  after(Blob.prototype, "arrayBuffer", (blob, _, result) => {
    const info = sourceOf(blob);
    if (info) sideEffect(result, value => {
      origins.set(value, info);
      flow(info, "materialize_bytes");
    });
  });
  after(SubtleCrypto.prototype, "digest", (_, args, promise) => {
    const info = sourceOf(args[1]);
    if (info) sideEffect(promise, result => {
      origins.set(result, {...info, stage: "digest"});
      flow(info, "digest_completed");
    });
  });
  after(context, "putImageData", (_, args) => flow(sourceOf(args[0]), "image_data_reused"));
  after(URL, "createObjectURL", (_, args, result) => {
    const info = sourceOf(args[0]);
    if (!info) return;
    if (objectUrls.size >= 128) objectUrls.delete(objectUrls.keys().next().value);
    objectUrls.set(result, info);
    flow(info, "object_url_created");
  });
  after(URL, "revokeObjectURL", (_, args) => objectUrls.delete(args[0]));
  apply(EventTarget.prototype.addEventListener, window, ["click", event => {
    try {
      const path = event.composedPath();
      const anchor = path.find(node => node instanceof HTMLAnchorElement && node.hasAttribute("download"));
      if (anchor) flow(objectUrls.get(anchor.href), "download_activation", {trusted: event.isTrusted});
    } catch {}
  }, {capture: true, passive: true}]);
  after(XMLHttpRequest.prototype, "send", (_, args) => flow(sourceOf(args[0]), "xhr_send_invoked"));
  after(Navigator.prototype, "sendBeacon", (_, args, accepted) => {
    if (accepted) flow(sourceOf(args[1]), "beacon_queued");
  });
  after(globalThis, "fetch", (_, args) => {
    const init = args[1];
    // Own data properties only. Never invoke a caller-controlled body getter a second time.
    const descriptor = isObject(init) ? Object.getOwnPropertyDescriptor(init, "body") : undefined;
    if (descriptor && "value" in descriptor) flow(sourceOf(descriptor.value), "fetch_invoked");
  });
