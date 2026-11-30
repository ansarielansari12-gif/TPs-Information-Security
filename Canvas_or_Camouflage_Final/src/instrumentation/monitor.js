(() => {
  "use strict";
  const emit = globalThis.__canvasStudyEmit;
  const now = performance.now.bind(performance);
  const start = now();
  const documentTimeOrigin = performance.timeOrigin;
  const realm = Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-");
  const ids = new WeakMap();
  let nextCanvas = 0;
  let nextBlob = 0;
  let sequence = 0;
  const apply = Reflect.apply;
  const observe = (event_type, canvas, details) => {
    const event = {
      event_type,
      realm,
      sequence: ++sequence,
      timestamp_ms: now() - start,
      time_origin_ms: documentTimeOrigin + start,
      frame_origin: location.origin,
      main_frame: self === top,
      ...details,
    };
    if (canvas) {
      if (!ids.has(canvas)) ids.set(canvas, "c" + ++nextCanvas);
      event.canvas_id = ids.get(canvas);
      event.canvas_width = canvas.width;
      event.canvas_height = canvas.height;
    }
    void emit(event).catch(() => {});
  };
  const wrap = (prototype, name, describe, prepare) => {
    const descriptor = Object.getOwnPropertyDescriptor(prototype, name);
    const original = descriptor.value;
    function record(receiver, args, result) {
      try {
        const [canvas, details] = describe(receiver, args, result);
        observe(name, canvas, details);
      } catch {
        // A logging failure must preserve the original API's behavior.
      }
    }
    const wrapped = {
      [name](...args) {
        const nativeArgs = prepare ? prepare(this, args) : args;
        const result = apply(original, this, nativeArgs);
        record(this, args, result);
        return result;
      },
    }[name];
    Object.defineProperty(wrapped, "length", { value: original.length });
    Object.defineProperty(prototype, name, { ...descriptor, value: wrapped });
  };
  const context = CanvasRenderingContext2D.prototype;
  const readState = (canvas) => {
    const canvas_in_dom = canvas.isConnected && canvas.ownerDocument === document;
    if (!canvas_in_dom) return { canvas_in_dom, canvas_visible: false };
    const style = getComputedStyle(canvas);
    const box = canvas.getBoundingClientRect();
    return {
      canvas_in_dom,
      canvas_visible: style.display !== "none" && style.visibility === "visible"
        && Number(style.opacity) > 0 && box.width > 0 && box.height > 0,
    };
  };
  const requestedMime = (value) => {
    if (value === undefined) return "image/png";
    if (typeof value !== "string") return null;
    const lower = value.toLowerCase();
    return ["image/png", "image/jpeg", "image/webp"].includes(lower) ? lower : "other";
  };
  wrap(HTMLCanvasElement.prototype, "toDataURL", (canvas, [mime], result) => [
    canvas, {
      ...readState(canvas),
      requested_mime: requestedMime(mime),
      output_mime: /^data:(image\/(?:png|jpeg|webp))[;,]/.exec(result)?.[1] ?? null,
      has_output: result !== "data:,",
    },
  ]);
  wrap(HTMLCanvasElement.prototype, "toBlob", (canvas, args) => [
    canvas, { ...readState(canvas), requested_mime: requestedMime(args[1]),
      readback_id: args.readbackId },
  ], (canvas, args) => {
    const callback = args[0];
    if (typeof callback !== "function") return args;
    const readbackId = ++nextBlob;
    args.readbackId = readbackId;
    const nativeArgs = [...args];
    nativeArgs[0] = function (blob) {
      try {
        const type = blob?.type;
        observe("toBlobComplete", canvas, {
          readback_id: readbackId,
          has_output: blob != null,
          output_mime: ["image/png", "image/jpeg", "image/webp"].includes(type) ? type : null,
        });
      } catch {
        // Delivery of the original callback must survive observation errors.
      }
      return apply(callback, this, arguments);
    };
    return nativeArgs;
  });
  wrap(context, "getImageData", (ctx, args, result) => {
    const [sx, sy, sw, sh] = args.slice(0, 4).map((value) =>
      typeof value === "number" && Number.isFinite(value) ? Math.trunc(value) : null);
    return [ctx.canvas, {
      ...readState(ctx.canvas),
      sx, sy, sw, sh,
      read_width: result.width,
      read_height: result.height,
      read_area: result.width * result.height,
    }];
  });
  for (const name of ["fillText", "strokeText"]) {
    wrap(context, name, (ctx, [value]) => {
      const characters = typeof value === "string" ? Array.from(value) : null;
      const style = name === "fillText" ? ctx.fillStyle : ctx.strokeStyle;
      return [ctx.canvas, {
        text_length: characters?.length ?? null,
        distinct_character_count: characters ? new Set(characters).size : null,
        contains_non_ascii: characters ? characters.some((char) => char.codePointAt(0) > 127) : null,
        current_font: ctx.font,
        current_color: typeof style === "string" ? style : null,
      }];
    });
  }
  for (const name of ["fillRect", "strokeRect", "drawImage", "save", "restore",
    "translate", "rotate", "scale", "clearRect", "putImageData", "fill", "stroke", "reset"]) {
    if (Object.hasOwn(context, name)) wrap(context, name, (ctx) => [ctx.canvas, {}]);
  }
  const add = EventTarget.prototype.addEventListener;
  for (const name of ["click", "pointerdown", "keydown"]) {
    apply(add, window, [name, (event) => {
      try {
        observe(name, null, { is_trusted: event.isTrusted });
      } catch {
        // Interaction observation is best effort.
      }
    }, { capture: true, passive: true }]);
  }
  wrap(EventTarget.prototype, "addEventListener", (target, [name]) => {
    const canvas = target instanceof HTMLCanvasElement ? target : null;
    const target_type = canvas ? "canvas" : target === window ? "window"
      : target === document ? "document" : target instanceof Element ? "element" : "other";
    const standardEvents = ["click", "pointerdown", "pointerup", "keydown", "keyup",
      "load", "mousemove", "mousedown", "mouseup", "touchstart", "touchend", "resize"];
    return [canvas, { target_type, listener_type: standardEvents.includes(name) ? name : "other" }];
  });
})();
