/**
 * Draws a photo character: the face is a 3D mesh wearing the photo, everything else is the photo itself, moved along.
 * three.js is handed in, so that only pages with such a character load it.
 */
import { gridIndex, projection } from "./data.mjs";

export function createScene(THREE, canvas, { keepPicture = false } = {}) {
  // The mouth is drawn in two layers. INSIDE (throat, tongue, teeth) goes to a texture of its own, the skin
  // to another with a hole where the lips are apart, and `compose` puts them together: there the hole says
  // how much light gets in, so the lips have a soft edge and shade what is behind them.
  // Per part: colour, how fast it darkens behind the lips (per metre) and towards the corners of the mouth, where
  // the cheeks close off the back teeth.
  const PARTS = {
    tongue: { colour: 0xe0857e, fade: 40, corner: 2.2 }, gums: { colour: 0x94504c, fade: 30, corner: 4 },
    mouth: { colour: 0x6e322c, fade: 30, corner: 1.5 }, teeth: { fade: 16, corner: 2.6, raise: 0.0052, matt: true }, upper: { colour: 0xdccfb8, fade: 20, corner: 1.5 },
  };

  /** Lit like the rest, then darker with every centimetre behind the lips, down to a deep red but never black. */
  function insideMaterial(part, lipDepth, light, colour = PARTS[part].colour) {
    const { fade, corner, raise = 0, matt = false } = PARTS[part];
    const material = new THREE.MeshPhongMaterial({ color: new THREE.Color(colour).multiplyScalar(light), specular: matt ? 0x080706 : 0x2a2220, shininess: 28, side: THREE.DoubleSide, vertexColors: true });
    material.customProgramCacheKey = () => part;
    material.userData.raise = { value: raise };
    material.onBeforeCompile = shader => {
      shader.uniforms.lipDepth = { value: lipDepth };
      // The fitted head keeps its lower teeth down behind the lip, where no opening shows them. People show theirs.
      if (raise) shader.vertexShader = shader.vertexShader.replace('#include <morphtarget_vertex>', `#include <morphtarget_vertex>\ntransformed.yz += vec2(raise, -0.0015);`).replace('void main() {', 'uniform float raise;\nvoid main() {');
      if (raise) shader.uniforms.raise = material.userData.raise;
      shader.fragmentShader = shader.fragmentShader
        .replace('void main() {', 'uniform float lipDepth;\nvoid main() {')
        // vColor falls from 1 at the middle of the mouth to 0.3 at its corners.
        .replace('#include <color_fragment>', `diffuseColor.rgb *= pow(vColor, vec3(${corner.toFixed(1)}));`)
        .replace('#include <opaque_fragment>', `outgoingLight = outgoingLight * exp(-${fade.toFixed(1)} * max(0.0, vViewPosition.z - lipDepth)) + vec3(0.020, 0.0055, 0.0045);\n#include <opaque_fragment>`);
    };
    return material;
  }

  /** The person's own upper teeth on a smooth sheet; they belong to the skull, so nothing moves them. */
  function buildTeeth({ rows, columns, points }, texture) {
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.Float32BufferAttribute(points, 3));
    geometry.setAttribute('uv', new THREE.Float32BufferAttribute(
      Array.from({ length: rows * columns }, (_, i) => [(i % columns) / (columns - 1), 1 - Math.floor(i / columns) / (rows - 1)]).flat(), 2));
    geometry.setIndex(gridIndex(rows, columns));
    const sheet = new THREE.Mesh(geometry, new THREE.MeshBasicMaterial({ map: texture, transparent: true, depthWrite: false, side: THREE.DoubleSide }));
    sheet.frustumCulled = false;
    return sheet;
  }

  /**
   * The photo around the face, as a grid that moves with the mouth channels (gnm_talk.around). Drawn into a texture
   * that says how far away the photo pixel now shown there was; `compose` looks the photo up through it. Without this
   * a jaw that narrows or drops leaves the photo's own jaw line standing beside it.
   */
  function buildAround({ around, flow }) {
    if (!flow) return null;
    const { channels, rows, columns, box = [0, 0, 1, 1] } = around, count = rows * columns;       // box: the part of the photo the grid is on
    const flat = (n, xy) => new THREE.Float32BufferAttribute(Float32Array.from({ length: n * 3 }, (_, i) => i % 3 === 2 ? 0 : xy(Math.floor(i / 3), i % 3)), 3);
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', flat(count, (v, k) => box[k] + box[k + 2] * (k ? 1 - Math.floor(v / columns) / (rows - 1) : (v % columns) / (columns - 1))));
    geometry.setIndex(gridIndex(rows, columns));
    geometry.morphTargetsRelative = true;
    geometry.morphAttributes.position = Array.from({ length: channels }, (_, c) => flat(count, (v, k) => flow[(c * count + v) * 2 + k]));
    const mesh = new THREE.Mesh(geometry, new THREE.ShaderMaterial({ side: THREE.DoubleSide, depthTest: false, depthWrite: false,
      vertexShader: `
        #include <morphtarget_pars_vertex>
        varying vec2 back;
        void main() {
          #include <begin_vertex>
          #include <morphtarget_vertex>
          back = position.xy - transformed.xy;
          gl_Position = vec4(transformed.xy * 2.0 - 1.0, 0.0, 1.0);
        }`,
      fragmentShader: 'varying vec2 back; void main() { gl_FragColor = vec4(back, 0.0, 1.0); }' }));
    mesh.frustumCulled = false;
    return mesh;
  }

  const HIDDEN = new THREE.MeshBasicMaterial({ visible: false });

  function buildHead(portrait, texture, teeth) {
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.BufferAttribute(portrait.positions, 3));
    geometry.setAttribute('uv', new THREE.BufferAttribute(portrait.uvs, 2));
    geometry.setAttribute('color', new THREE.BufferAttribute(Float32Array.from({ length: portrait.vertices * 3 }, (_, i) => portrait.shade[Math.floor(i / 3)]), 3));
    geometry.setIndex(new THREE.BufferAttribute(portrait.index, 1));
    geometry.morphTargetsRelative = true;
    geometry.morphAttributes.position = portrait.moves.map(move => new THREE.BufferAttribute(move, 3));
    geometry.computeVertexNormals();
    const names = Object.keys(portrait.groups);
    names.forEach((name, i) => geometry.addGroup(portrait.groups[name].start, portrait.groups[name].count, i));
    const layer = materials => {
      const mesh = new THREE.Mesh(geometry, names.map(name => materials[name] ?? HIDDEN));
      mesh.frustumCulled = false;
      return mesh;
    };
    // A dim photo needs a dim mouth: scale it by how bright the skin is.
    const [red, green, blue] = portrait.skin, light = Math.min(1, (0.3 * red + 0.59 * green + 0.11 * blue) / 190);
    const { depth, box, tooth } = mouthOf(portrait, teeth);
    const inside = layer({
      mouth: insideMaterial('mouth', depth, light), tongue: insideMaterial('tongue', depth, light),
      gums: insideMaterial('gums', depth, light), teeth: insideMaterial('teeth', depth, 0.92, new THREE.Color(tooth).multiply(new THREE.Color(1.04, 0.97, 0.87))),
      ...(teeth ? {} : { upper: insideMaterial('upper', depth, light) }),
    });
    const sheet = teeth && buildTeeth(portrait.teeth, teeth), lower = inside.material[names.indexOf('teeth')].userData.raise, raised = lower.value;
    if (sheet) inside.add(sheet);
    const face = new THREE.MeshBasicMaterial({ map: texture, vertexColors: true, side: THREE.DoubleSide });
    // The throat also stands in the skin layer, unseen, so that no skin behind it shows through the lips.
    const skin = layer({
      mouth: new THREE.MeshBasicMaterial({ colorWrite: false, side: THREE.DoubleSide, polygonOffset: true, polygonOffsetFactor: 0, polygonOffsetUnits: 9000 }),
      photo: face,
    });
    return { inside, skin, sheet, box, channels: portrait.channels, around: buildAround(portrait),
      /** 1: as fitted. Less lets the lips cover the teeth, more brings both rows into the opening. */
      showTeeth(share) {
        const less = Math.max(0, 1 - share), more = Math.max(0, share - 1);
        if (sheet) sheet.position.y = 0.0025 * less + 0.0040 * less * less - 0.0030 * more;
        lower.value = raised * (1 - 1.2 * less + 0.4 * more);
      } };
  }

  /** Where the mouth is in the photo, how far away the lips are, and the colour of this person's teeth. */
  function mouthOf(portrait, teeth) {
    const { start, count } = portrait.groups.mouth, { positions, uvs, index } = portrait;
    let depth = Infinity, left = 1, right = 0, low = 1, high = 0;
    for (let i = start; i < start + count; i++) {
      const v = index[i];
      depth = Math.min(depth, -positions[v * 3 + 2]);
      [left, right] = [Math.min(left, uvs[v * 2]), Math.max(right, uvs[v * 2])];
      [low, high] = [Math.min(low, uvs[v * 2 + 1]), Math.max(high, uvs[v * 2 + 1])];
    }
    let tooth = 0xdccfb8;
    if (teeth) {
      const canvas = Object.assign(document.createElement('canvas'), { width: 32, height: 14 });
      const context = canvas.getContext('2d', { willReadFrequently: true });
      context.drawImage(teeth.image, 0, 0, 32, 14);
      const pixels = context.getImageData(11, 6, 10, 2).data, sum = [0, 0, 0];
      for (let i = 0; i < pixels.length; i += 4) for (let k = 0; k < 3; k++) sum[k] += pixels[i + k] * 4 / pixels.length;
      tooth = new THREE.Color().setRGB(...sum.map(v => v / 255), THREE.SRGBColorSpace).getHex();
    }
    return { depth, tooth, box: [(left + right) / 2, (low + high) / 2, (right - left) / 2, (high - low) / 2] };
  }

  const COMPOSE = /* glsl */`
    uniform sampler2D photo, inside, skin, matte, ground, around;
    uniform float solid;       // 1: ground is the room behind the person; 0: nothing is, and the page shows through
    uniform vec2 texel;        // one skin-layer pixel
    uniform vec4 box;          // the closed mouth in the photo: centre, half size
    uniform vec4 head;         // chin to crown in the photo (y up): centre, radii; zero radii keep the photo still
    uniform vec4 pose;         // turn, nod and tilt, in radians
    uniform vec2 shift;        // the head's own drift, and the breath that lifts the shoulders (photo heights)
    uniform vec2 body;         // a standing figure's lean at the shoulders and rise of the chest (photo heights)
    uniform float aspect;      // photo width / height
    uniform float blink;       // 1: eyes shut
    uniform vec4 eyes[2];      // each eye: left and right corner, how thick the lashes are, how much lid shows above them
    uniform vec4 upper[2], lower[2];           // the lid edges as y = v.x + v.y t + v.z t^2 + v.w t^3 + (fourth) t^4
    uniform vec4 fourth;       // t^4 of upper and lower, first eye and second
    varying vec2 on;
    // Where in the photo the person is moved from to show this pixel. The head turns as a dome, hair and all: what
    // is near the camera travels furthest. The neck bends, the shoulders stay, and the background is not asked.
    vec2 swayed(vec2 p) {
      if (head.z <= 0.0) return p;
      // A standing figure shifts its weight: nothing at the foot of the picture, all of it at the shoulders, and the
      // head goes along on top. Only then does the head do anything of its own.
      float up = max(p.y, 0.0) / max(head.y - 1.7 * head.w, 0.1);
      p -= vec2(body.x * pow(min(up, 1.6), 1.5) / aspect, body.y * smoothstep(0.35, 0.95, up));
      vec2 size = head.zw * vec2(1.32, 1.28), d = (p - head.xy - vec2(0.0, 0.10 * head.w)) / size;
      float below = head.y - head.w - p.y;                                         // under the chin
      float held = 1.0 - smoothstep(-0.02, 0.9 * head.w, below);
      held *= smoothstep(0.0, 0.07, min(p.x, 1.0 - p.x));                          // hair that the frame cuts off
      float dome = sqrt(1.0 - 0.8 * min(dot(d, d), 1.0)) * size.x * aspect;        // depth, in photo heights
      vec2 neck = vec2(head.x, head.y - head.w), arm = (p - neck) * vec2(aspect, 1.0);
      vec2 move = vec2(pose.x * dome + shift.x, -pose.y * dome) + pose.z * vec2(-arm.y, arm.x);
      vec2 breath = vec2(0.0, shift.y) * smoothstep(-0.25, 0.25, below / head.w);
      return p - (move * held + breath) / vec2(aspect, 1.0);
    }
    // A blink slides the lid the photo has, lashes and all, down to the lower one. On the way the lashes turn: upright
    // on the lid while the eye is open, hanging below its edge once it is shut.
    vec4 lids(vec2 p, vec4 cover) {
      if (blink <= 0.0) return cover;
      for (int e = 0; e < 2; e++) {
        float t = (p.x - eyes[e].x) / (eyes[e].y - eyes[e].x) * 2.0 - 1.0;
        if (abs(t) >= 1.0) continue;
        vec4 powers = vec4(1.0, t, t * t, t * t * t);
        vec2 four = e == 0 ? fourth.xy : fourth.zw;
        float top = dot(upper[e], powers) + four.x * t * t * t * t, bottom = dot(lower[e], powers) + four.y * t * t * t * t;
        float edge = mix(top, min(top, bottom), blink), lash = eyes[e].z, lid = eyes[e].w, crease = top + lash + lid;
        float turned = smoothstep(0.45, 1.0, blink), up = p.y - edge, soft = 1.25 * fwidth(p.y);
        if (p.y >= crease) continue;
        if (turned > 0.0 && up > -lash && up < soft) {            // right up to the edge, or a pale line parts lashes and lid
          const vec3 light = vec3(0.3, 0.59, 0.11);
          float hair = dot(textureLod(skin, vec2(p.x, top + max(-up, 0.12 * lash)), 0.0).rgb, light) / max(dot(textureLod(skin, vec2(p.x, crease - 0.4 * lid), 1.0).rgb, light), 0.01);
          cover.rgb *= mix(1.0, clamp(hair, 0.2, 1.0), turned * 0.8);
        }
        if (up > -soft) {
          vec4 upright = textureLod(skin, vec2(p.x, up < lash ? top + max(up, 0.0) : crease - (crease - p.y) / (crease - edge - lash) * lid), 0.0);
          vec4 bare = textureLod(skin, vec2(p.x, crease - (crease - p.y) / (crease - edge) * lid), 0.0);
          vec4 rim = textureLod(skin, vec2(p.x, top + 0.12 * lash), 0.0);
          bare = mix(bare, rim, 1.0 - smoothstep(0.10 * lash, 0.32 * lash, up));
          cover = mix(cover, mix(upright, bare, turned), smoothstep(-soft, soft, up));
        }
      }
      return cover;
    }
    float hole(vec2 p, float lod) { return 1.0 - textureLod(skin, p, lod).a; }
    float wide(vec2 p, float r, float lod) {
      float sum = 2.0 * hole(p, lod);
      for (int i = 0; i < 6; i++) { float a = 1.0472 * float(i); sum += hole(p + r * texel * vec2(cos(a), sin(a)), lod); }
      return sum / 8.0;
    }
    // How near the outline of the face is: a hole in the skin that has no mouth behind it.
    float outline(vec2 p, float r, float lod) {
      float sum = 0.0;
      for (int i = 0; i < 8; i++) { float a = 0.7854 * float(i); vec2 q = p + r * texel * vec2(cos(a), sin(a)); sum += hole(q, lod) * (1.0 - texture2D(inside, q).a); }
      return sum / 8.0;
    }
    void main() {
      vec2 at = swayed(on);
      vec2 from = at + texture2D(around, at).xy;       // the photo gives way to the jaw
      float them = texture2D(matte, from).r;
      vec3 room = solid > 0.5 ? texture2D(ground, on).rgb : vec3(0.0);
      if (them <= 0.0) {
        gl_FragColor = vec4(room, solid);
        #include <colorspace_fragment>
        return;
      }
      vec4 cover = textureLod(skin, at, 0.0);          // straight from the clear colour, so already premultiplied
      vec3 behind = texture2D(photo, from).rgb;
      vec2 away = (at - box.xy) / vec2(box.z * 1.5, box.w * 3.0 + 0.06);
      if (dot(away, away) < 1.0) {
        float unit = box.z / texel.x;                       // half a mouth, in pixels: every size below follows it
        float finer = clamp(log2(unit / 107.0), -2.5, 0.0);  // so do the blurred copies, or a small mouth is mixed with the cheeks
        float near = wide(at, unit * 0.035, max(0.0, 2.0 + finer));
        if (near > 0.0) {
          // The photo is soft; a hard cut through it looks pasted.
          vec4 soft = vec4(0.0);
          for (int y = -2; y <= 2; y++) for (int x = -2; x <= 2; x++) {
            float w = exp(-0.35 * float(x * x + y * y));
            soft += w * vec4(textureLod(skin, at + max(unit * 0.007, 0.75) * texel * vec2(x, y), 0.0));
          }
          soft /= SOFT_SUM;
          cover = mix(cover, soft, smoothstep(0.0, 0.15, near));
          // Light comes in between the lips, mostly from above and in front: little of it through a narrow gap,
          // least right under the upper lip.
          float open = wide(at, unit * 0.13, 4.0 + finer);
          float above = 0.5 * hole(at + vec2(0.0, unit * 0.07) * texel, 3.0 + finer) + 0.5 * hole(at + vec2(0.0, unit * 0.16) * texel, 4.0 + finer);
          float lit = mix(0.25, 1.0, smoothstep(0.10, 0.62, open)) * mix(0.50, 1.0, smoothstep(0.05, 0.78, above));
          // Shade in a mouth is red, not grey: its light has bounced off the lips and the gums.
          // Elsewhere, such as the slit under the jaw, a gap in the skin shows the photo as before.
          // Drawn without multisampling, so the edges of the teeth are smoothed here.
          vec4 within = 4.0 * texture2D(inside, at);
          for (int i = 0; i < 8; i++) { float a = 0.7854 * float(i); within += texture2D(inside, at + max(unit * 0.013, 1.0) * texel * vec2(cos(a), sin(a))); }
          within /= 12.0;
          vec3 seen = within.rgb * mix(vec3(0.42, 0.20, 0.16), vec3(1.0), lit) * mix(0.55, 1.0, lit);
          // Through a slit one sees neither teeth nor throat but the shade between two lips, in the lips' own colour.
          vec4 around = textureLod(skin, at, 3.6 + finer);
          vec3 slit = around.rgb / max(around.a, 0.05) * mix(vec3(0.80, 0.62, 0.64), vec3(0.34, 0.13, 0.15), smoothstep(0.03, 0.24, open));   // a hair's breadth hardly shows
          behind = behind * (1.0 - within.a) + within.a * mix(slit, seen, smoothstep(0.16, 0.46, open));
        }
      }
      // The mesh ends in a hard line; in the photo the cheek runs softly into the hair. The photo underneath moves
      // along, so near its outline the mesh hands over to it.
      if (cover.a > 0.0) {
        float unit = box.z / texel.x;
        cover *= 1.0 - smoothstep(0.02, 0.40, outline(at, unit * 0.075, clamp(log2(unit * 0.045), 0.0, 5.0)));
      }
      if (cover.a > 0.0) cover = lids(at, cover);
      vec3 person = cover.rgb + behind * (1.0 - cover.a);
      gl_FragColor = solid > 0.5 ? vec4(mix(room, person, them), 1.0) : vec4(person, them);
      #include <colorspace_fragment>
    }`.replaceAll('SOFT_SUM', (() => { let s = 0; for (let y = -2; y <= 2; y++) for (let x = -2; x <= 2; x++) s += Math.exp(-0.35 * (x * x + y * y)); return s.toFixed(5); })());

  function lights() {
    const scene = new THREE.Scene();
    scene.add(new THREE.HemisphereLight(0xffffff, 0x554444, 1.6));
    const key = new THREE.DirectionalLight(0xffffff, 1.6);
    key.position.set(0.2, 0.5, 1);
    scene.add(key);
    return scene;
  }

  const STILL = { turn: 0, nod: 0, tilt: 0, lean: 0, breath: 0, drift: 0 };

  // Pixels drawn per CSS pixel at most. The layers take 16 bytes for each: at a phone's 3 x 1.25 they alone came to
  // some 160 MB, for detail a photo of this size does not have.
  const SHARPEST = 2;

  function stage() {
    // No multisampling: with it NVIDIA's OpenGL ES driver on Linux drops the skin or the teeth from about one
    // redraw in four. The canvas is drawn at SCALE times the photo instead and the page shrinks it.
    const renderer = new THREE.WebGLRenderer({ canvas, antialias: false, alpha: true, premultipliedAlpha: false, preserveDrawingBuffer: keepPicture });
    // Half floats: the layers hold linear light, and eight bits of it would band in the dark of the mouth.
    const layer = mipmaps => new THREE.WebGLRenderTarget(1, 1, { type: THREE.HalfFloatType, generateMipmaps: mipmaps,
      minFilter: mipmaps ? THREE.LinearMipmapLinearFilter : THREE.LinearFilter });
    const [inside, skin, around] = [layer(false), layer(true), layer(false)];
    const uniforms = { photo: { value: null }, matte: { value: null }, ground: { value: null }, solid: { value: 0 }, eyes: { value: [new THREE.Vector4(), new THREE.Vector4()] }, upper: { value: [new THREE.Vector4(), new THREE.Vector4()] }, lower: { value: [new THREE.Vector4(), new THREE.Vector4()] }, fourth: { value: new THREE.Vector4() }, blink: { value: 0 }, inside: { value: inside.texture }, skin: { value: skin.texture }, around: { value: around.texture },
      head: { value: new THREE.Vector4() }, pose: { value: new THREE.Vector4() }, shift: { value: new THREE.Vector2() }, body: { value: new THREE.Vector2() }, aspect: { value: 1 },
      texel: { value: new THREE.Vector2() }, box: { value: new THREE.Vector4() } };
    const screen = new THREE.Mesh(new THREE.PlaneGeometry(2, 2), new THREE.ShaderMaterial({ uniforms, depthTest: false, depthWrite: false,
      vertexShader: 'varying vec2 on; void main() { on = uv; gl_Position = vec4(position.xy, 0.0, 1.0); }', fragmentShader: COMPOSE, blending: THREE.NoBlending }));
    screen.frustumCulled = false;
    const scenes = { inside: lights(), skin: new THREE.Scene(), around: new THREE.Scene(), screen: new THREE.Scene().add(screen) };
    const camera = new THREE.Camera();
    let photo = [1, 1], scale = 1, fault = null;
    // three.js only writes to the console when a shader does not compile, and goes on with nothing in the picture.
    renderer.debug.onShaderError = (gl, program) => {
      fault = `著色器無法使用：${gl.getProgramInfoLog(program) ?? ''}`.trim();
      console.error(`[avatar] ${fault}`);
    };
    return {
      renderer, camera, scenes, uniforms,
      /** As many pixels as the page shows, and a quarter more for a smooth edge; never past what the photo is worth. */
      fit() {
        const [w, h] = photo, box = renderer.domElement.getBoundingClientRect(), cover = getComputedStyle(renderer.domElement).objectFit === 'cover';
        const across = (cover ? Math.max : Math.min)(box.width, box.height * w / h), most = Math.min(2, 1620 / w);
        const wanted = across > 1 ? Math.min(most, Math.max(0.35, across * Math.min(devicePixelRatio * 1.25, SHARPEST) / w)) : most;
        if (Math.abs(wanted / scale - 1) > 0.12 || (wanted === most && scale < most)) this.resize(w, h, wanted);
      },
      resize(w, h, SCALE = Math.min(2, 1620 / w)) {
        photo = [w, h];
        scale = SCALE;
        renderer.setSize(Math.round(w * SCALE), Math.round(h * SCALE), false);
        skin.setSize(w * SCALE, h * SCALE);
        inside.setSize(w * SCALE, h * SCALE);
        around.setSize(w, h);
        uniforms.aspect.value = w / h;
        uniforms.texel.value.set(1 / (w * SCALE), 1 / (h * SCALE));
      },
      draw() {
        renderer.setClearColor(0x000000, 0);
        for (const [scene, target] of [[scenes.inside, inside], [scenes.skin, skin], [scenes.around, around], [scenes.screen, null]]) {
          renderer.setRenderTarget(target);
          renderer.render(scene, camera);
        }
      },
      /** Runs a drawing and throws when nothing came of it; WebGL itself never does. */
      prove(paint) {
        const gl = renderer.getContext();
        fault = null;
        paint();
        for (const target of [inside, skin, around]) {
          renderer.setRenderTarget(target);
          if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) fault ??= '不支援需要的畫布格式';
        }
        renderer.setRenderTarget(null);
        if (gl.isContextLost()) fault = 'WebGL 已中斷';
        if (fault) throw new Error(`照片人物無法在這個瀏覽器顯示（${fault}）`);
      },
      dispose() { inside.dispose(); skin.dispose(); around.dispose(); renderer.dispose(); },
    };
  }

  const view = stage();
  // Who is on screen: the character, its meshes and its textures.
  let on = null;
  const drop = texture => { texture.dispose(); texture.image?.close?.(); };
  const free = ({ head, textures }) => {
    head.skin.geometry.dispose();
    head.sheet?.geometry.dispose();
    head.sheet?.material.dispose();
    for (const mesh of [head.inside, head.skin]) for (const material of mesh.material) if (material !== HIDDEN) material.dispose();
    head.around?.geometry.dispose();
    head.around?.material.dispose();
    textures.forEach(drop);
  };
  /** Puts one character in the picture and takes the one before out, without freeing it. */
  const put = next => {
    const { uniforms, camera, scenes } = view, layers = ['inside', 'skin', 'around'];
    for (const name of layers) if (on?.head[name]) scenes[name].remove(on.head[name]);
    on = next;
    if (!on) return;
    const { character, head, person, matte, ground } = on;
    for (const name of layers) if (head[name]) scenes[name].add(head[name]);
    view.resize(...character.size);
    camera.projectionMatrix.fromArray(projection(character.intrinsics, character.size)).transpose();
    camera.projectionMatrixInverse.copy(camera.projectionMatrix).invert();
    uniforms.photo.value = person;
    uniforms.matte.value = matte;
    uniforms.ground.value = ground;
    uniforms.solid.value = ground ? 1 : 0;
    uniforms.box.value.set(...head.box);
    for (const eye of uniforms.eyes.value) eye.set(0, 0, 0, 0);
    (character.eyes ?? []).forEach(({ x, upper, lower, lash, lid }, e) => {
      uniforms.eyes.value[e].set(...x, lash, lid);
      uniforms.upper.value[e].fromArray(upper);
      uniforms.lower.value[e].fromArray(lower);
      uniforms.fourth.value.setComponent(e * 2, upper[4]).setComponent(e * 2 + 1, lower[4]);
    });
    const [x, y, across, up] = character.head;
    uniforms.head.value.set(x, 1 - y, across, up);
  };
  return {
    /**
     * pictures: decoded person, matte, teeth and, for a photo with its own room, ground.
     * Drawn once before the character already there is let go: if this browser cannot, that one is put back.
     */
    show(character, pictures) {
      const textures = [], texture = (picture, colour = true) => {
        const made = Object.assign(new THREE.Texture(picture), { flipY: false, needsUpdate: true });
        if (colour) made.colorSpace = THREE.SRGBColorSpace;
        textures.push(made);
        return made;
      };
      const person = texture(pictures.person), matte = texture(pictures.matte, false), teeth = texture(pictures.teeth);
      const ground = pictures.ground ? texture(pictures.ground) : null, before = on;
      let next;
      try { next = { character, person, matte, ground, textures, head: buildHead(character, person, teeth) }; } catch (error) { textures.forEach(drop); throw error; }
      try {
        put(next);
        view.prove(() => this.draw({}, STILL));
      } catch (error) {
        put(before);
        free(next);
        throw error;
      }
      if (before) free(before);
    },
    /** weights: one per channel of the character; motion: what createMotion returns. */
    draw(weights, motion, { teeth = 1 } = {}) {
      if (!on) return;
      const { uniforms } = view, { head } = on, tall = uniforms.head.value.w, blink = weights.blink ?? 0;
      // With the shoulders in the picture a head swaying by itself looks loose on its neck: the smaller the head in
      // the photo, the more the body carries the movement and the less the head adds to it.
      const k = Math.min(1, Math.max(0, (0.30 - tall) / 0.15)), whole = k * k * (3 - 2 * k), far = Math.min(1, tall / 0.4) * (1 - whole);
      uniforms.pose.value.set(motion.turn * (1 - 0.67 * whole), motion.nod * (1 - 0.35 * whole), motion.tilt * (1 - 0.67 * whole), 0);
      uniforms.body.value.set(motion.lean * whole, 0.75 * motion.breath * whole);
      uniforms.shift.value.set(motion.drift * far, motion.breath * far);
      uniforms.blink.value = blink;
      head.showTeeth(teeth);
      // The mouth channels come first, and only they move the edge of the face.
      head.around?.morphTargetInfluences.forEach((_, i, all) => { all[i] = weights[head.channels[i]] ?? 0; });
      head.channels.forEach((name, i) => { head.skin.morphTargetInfluences[i] = head.inside.morphTargetInfluences[i] = weights[name] ?? 0; });
      view.draw();
    },
    fit: () => view.fit(),
    dispose() {
      const last = on;
      put(null);
      if (last) free(last);
      view.dispose();
    },
  };
}
