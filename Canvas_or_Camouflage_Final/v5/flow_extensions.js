  // Transient equality approximation. These fixed-size fingerprints never enter the event log.
  const strings = new Map();
  const signature = value => {
    if (typeof value !== "string" || value.length > 1048576 || !value.length) return undefined;
    let a = 2166136261, b = 5381;
    for (let i=0; i<value.length; i++) {
      a = Math.imul(a ^ value.charCodeAt(i), 16777619);
      b = Math.imul(b, 33) ^ value.charCodeAt(i);
    }
    return value.length + ":" + a + ":" + b;
  };
  const stringSource = value => strings.size && typeof value === "string" ? strings.get(signature(value)) : undefined;
  const setString = (value, info) => {
    const key = signature(value);
    if (!key) return false;
    if (strings.size >= 32 && !strings.has(key)) strings.delete(strings.keys().next().value);
    strings.set(key, info);
    return true;
  };
  after(HTMLCanvasElement.prototype, "toDataURL", (canvas, _, result) => {
    if (!result.startsWith("data:image/") || result.length > 1048576) return;
    const info = {canvas, api:"toDataURL", stage:"encoded_string", id:++nextFlow};
    if (setString(result, info)) flow(info, "readback");
  });
  for (const prototype of [Object.getPrototypeOf(Uint8Array.prototype), ArrayBuffer.prototype]) {
    after(prototype, "slice", (source, _, result) => {
      const info = sourceOf(source);
      if (!info) return;
      origins.set(result, info);
      if (ArrayBuffer.isView(result)) origins.set(result.buffer, info);
      flow(info, "observed_slice");
    });
  }
  after(JSON, "stringify", (_, args, result) => {
    const info = stringSource(args[0]);
    if (info && setString(result, {...info, stage:"serialized_string"})) flow(info, "primitive_serialized");
  });
  after(TextEncoder.prototype, "encode", (_, args, result) => {
    const info = stringSource(args[0]);
    if (info) {
      origins.set(result, info); origins.set(result.buffer, info);
      flow(info, "text_encoded");
    }
  });
  after(globalThis, "fetch", (_, args, promise) => {
    const info = typeof args[0] === "string" && args[0].startsWith("data:image/") ? stringSource(args[0]) : undefined;
    if (info) sideEffect(promise, response => {
      origins.set(response, info);
      flow(info, "data_url_response");
    });
    const d = isObject(args[1]) ? Object.getOwnPropertyDescriptor(args[1],"body") : undefined;
    if (d && "value" in d) flow(stringSource(d.value), "fetch_invoked");
  });
  for (const method of ["arrayBuffer","blob"]) {
    after(Response.prototype, method, (response, _, promise) => {
      const info = sourceOf(response);
      if (info) sideEffect(promise, value => {
        origins.set(value, info);
        flow(info, method === "blob" ? "response_blob" : "materialize_bytes");
      });
    });
  }
  after(XMLHttpRequest.prototype, "send", (_, args) => flow(stringSource(args[0]), "xhr_send_invoked"));
  after(Navigator.prototype, "sendBeacon", (_, args, accepted) => {
    if (accepted) flow(stringSource(args[1]), "beacon_queued");
  });
