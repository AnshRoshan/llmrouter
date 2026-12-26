// Original, projected-plane optics for LLM Router's existing V6 illustration.
// The exaggerated, ordered indices below make symbolic routing wavelengths
// legible at hero scale. They are NOT measurements of one glass material,
// provider properties, or a simulation of a passive wavelength filter.
export const PRISM = Object.freeze({
  outline: Object.freeze([[-.14, 1.32], [-1.07, -.83], [1.14, -.66]].map(Object.freeze)),
  position: Object.freeze([-2.15, .09, 0]),
  scale: .94,
  rotation: Object.freeze([.24, -.64, -.20]), // Three.js YXZ order
});
export const HUES = Object.freeze([0xff756e, 0xffb36b, 0xfbe07c, 0x89ecd0, 0x66ddef, 0x8fa9fc, 0xcba1f6]);
export const PORT_WAVELENGTHS = Object.freeze([0, 1, 2, 3, 5, 6]);
export const PORT_Y = Object.freeze([.13, .278, .426, .574, .722, .87]);
export const ILLUSTRATIVE_INDICES = Object.freeze([1.30, 1.39, 1.48, 1.56, 1.64, 1.71, 1.77]);
export const BEAM_Z = .79;
const EPS = 1e-7;
const add = (a,b) => [a[0]+b[0], a[1]+b[1]];
const sub = (a,b) => [a[0]-b[0], a[1]-b[1]];
const mul = (a,n) => [a[0]*n, a[1]*n];
const dot = (a,b) => a[0]*b[0]+a[1]*b[1];
const cross = (a,b) => a[0]*b[1]-a[1]*b[0];
const norm = a => {
  const magnitude = Math.hypot(...a);
  if (!Number.isFinite(magnitude) || magnitude<EPS) throw Error("Degenerate optical direction");
  return mul(a,1/magnitude);
};

// Rotate the cross-section in exactly the original mesh's YXZ order,
// project into the orthographic camera plane, then translate. This is a
// two-dimensional explanatory slice through the actual 3D optic.
export function projectPrism(z=0) {
  const [rx,ry,rz]=PRISM.rotation,[tx,ty]=PRISM.position,s=PRISM.scale;
  return PRISM.outline.map(([x,y])=>{
    const zx=s*(x*Math.cos(rz)-y*Math.sin(rz));
    const zy=s*(x*Math.sin(rz)+y*Math.cos(rz));
    const xTiltZ=zy*Math.sin(rx)+z*s*Math.cos(rx);
    return [tx+zx*Math.cos(ry)+xTiltZ*Math.sin(ry),ty+zy*Math.cos(rx)-z*s*Math.sin(rx)];
  });
}
export function refract(direction, normal, before, after) {
  if (!(before>0&&after>0)) throw Error("Invalid illustrative refractive index");
  const d=norm(direction);
  let n=norm(normal);
  if(dot(d,n)>0)n=mul(n,-1);
  const cos=-dot(d,n),eta=before/after,k=1-eta*eta*(1-cos*cos);
  if(k<0)return null; // no transmitted path (total internal reflection)
  return norm(add(mul(d,eta),mul(n,eta*cos-Math.sqrt(k))));
}
function rayEdge(origin, direction, polygon) {
  const intersections=[];
  for(let i=0;i<polygon.length;i++){
    const a=polygon[i],edge=sub(polygon[(i+1)%polygon.length],a),den=cross(direction,edge);
    if(Math.abs(den)<EPS)continue;
    const delta=sub(a,origin),t=cross(delta,edge)/den,u=cross(delta,direction)/den;
    if(t>EPS&&u>=-EPS&&u<=1+EPS)intersections.push({point:add(origin,mul(direction,t)),normal:norm([-edge[1],edge[0]]),edge:i,t});
  }
  intersections.sort((a,b)=>a.t-b.t);
  return intersections[0];
}
function lineHit(origin, direction, center, tangent) {
  const den=cross(direction,tangent);
  if(Math.abs(den)<EPS)throw Error("Optical selector is parallel to a ray");
  const t=cross(sub(center,origin),tangent)/den;
  if(t<=0)throw Error("Optical selector does not intersect the outgoing ray");
  return add(origin,mul(direction,t));
}
export function opticalPlan() {
  const polygon=projectPrism(),source=[-4.72,-.70],angle=25*Math.PI/180;
  const incident=[Math.cos(angle),Math.sin(angle)],entrance=rayEdge(source,incident,polygon);
  if(!entrance)throw Error("Incident beam missed the prism");
  const rays=ILLUSTRATIVE_INDICES.map(index=>{
    const inside=refract(incident,entrance.normal,1,index);
    if(!inside)throw Error("Unexpected incident reflection");
    const exit=rayEdge(add(entrance.point,mul(inside,EPS*10)),inside,polygon);
    if(!exit)throw Error("Optical path missed exit face");
    const direction=refract(inside,exit.normal,index,1);
    if(!direction||direction[0]<=0)throw Error("Unexpected reflected wavelength");
    return {index,inside,exit, direction};
  });
  const middle=rays[3],face=middle.exit.edge;
  if(!rays.every(r=>r.exit.edge===face))throw Error("Spectrum must share one physical exit face");
  let tangent=norm(sub(polygon[(face+1)%polygon.length],polygon[face]));
  if(tangent[1]<0)tangent=mul(tangent,-1);
  const normal=[tangent[1],-tangent[0]];
  const center=add(middle.exit.point,mul(middle.direction,(1-middle.exit.point[0])/middle.direction[0]));
  const intersections=rays.map((ray,i)=>{
    const point=lineHit(ray.exit.point,ray.direction,center,tangent);
    return {...ray,point,along:dot(sub(point,center),tangent),hue:HUES[i]};
  });
  const major=Math.max(1.58,...intersections.map(r=>Math.abs(r.along)+.15)),minor=.62,acrossXY=.65;
  if(major>1.8)throw Error("Illustrative dispersion falls outside selector footprint");
  const lens={center,tangent,normal,major,minor,acrossXY};
  // Add one small feather rail at each edge. Adjacent paths share the same
  // vertices so the fan is a continuous surface, not a bundle of thin lines.
  const rail = r => ({start:r.exit.point,end:r.point,hue:r.hue});
  const ext = (a,b) => ({
    start:add(a.exit.point,mul(sub(a.exit.point,b.exit.point),.25)),
    end:add(a.point,mul(sub(a.point,b.point),.25)),
    hue:a.hue,
  });
  const rails=[ext(intersections[0],intersections[1]),...intersections.map(rail),ext(intersections.at(-1),intersections.at(-2))];
  return {polygon,source,incident,entrance,rays:intersections,lens,rails};
}
export function outputControls(plan, port, targetY) {
  const ray=plan.rays[PORT_WAVELENGTHS[port]],p=ray.point;
  const first=Math.min(.28,Math.max(.13,(2.22-p[0])*.30));
  return [p,add(p,mul(ray.direction,first)),[2.04,targetY],[2.22,targetY]];
}
const hex=n=>"#"+n.toString(16).padStart(6,"0");
const svgPoint = ([x,y]) => [70*(x+5),180-70*y];
const fmt = n => Number(n.toFixed(2));
const svgXY = p => svgPoint(p).map(fmt).join(" ");
const svgCurve = points=>`M${svgXY(points[0])} C${svgXY(points[1])}, ${svgXY(points[2])}, ${svgXY(points[3])}`;

// The SVG has the same entrance, lens intersection and selected-beam geometry.
// It is generated at build time to remain useful with WebGL disabled or lost.
export function renderFallbackSvg() {
  const plan=opticalPlan(), {source,entrance,rays,lens,rails}=plan;
  const [cx,cy]=svgPoint(lens.center),skew=-lens.tangent[0]/lens.tangent[1];
  const ry=70*lens.major*lens.tangent[1],rx=70*lens.minor*lens.acrossXY*lens.normal[0];
  const incident=`M${svgXY(source)} L${svgXY(entrance.point)} L${svgXY(rays[3].exit.point)}`;
  const [outerTop,outerBottom]=[rails[0],rails.at(-1)],top=svgPoint(outerTop.end),bottom=svgPoint(outerBottom.end);
  const span=bottom[1]-top[1];
  // One continuous color gradient clipped to the traced fan outline instead
  // of separate stripes. Stops follow the actual projected lens crossings.
  const stops=[`<stop offset="0" stop-color="${hex(outerTop.hue)}" stop-opacity="0"/>`];
  for(const ray of rays){
    const pos=svgPoint(ray.point),offset=Math.max(0,Math.min(1,(pos[1]-top[1])/span));
    stops.push(`<stop offset="${offset.toFixed(4)}" stop-color="${hex(ray.hue)}" stop-opacity=".80"/>`);
  }
  stops.push(`<stop offset="1" stop-color="${hex(outerBottom.hue)}" stop-opacity="0"/>`);
  // A vertical color gradient stays defined at the exit even though the
  // lens itself is slanted. Blend white at the exact narrow apex into
  // the spectrum; this avoids a transparent dead zone in the static SVG.
  const x0=Math.min(svgPoint(outerTop.start)[0],svgPoint(outerBottom.start)[0]);
  const gradient=`<linearGradient id="op-fan-continuous" gradientUnits="userSpaceOnUse" x1="0" y1="${fmt(top[1])}" x2="0" y2="${fmt(bottom[1])}">${stops.join("")}</linearGradient><linearGradient id="op-fan-entry" gradientUnits="userSpaceOnUse" x1="${fmt(x0)}" y1="0" x2="${fmt(x0+50)}" y2="0"><stop stop-color="#fffdf7" stop-opacity=".95"/><stop offset="1" stop-color="#fffdf7" stop-opacity="0"/></linearGradient>`;
  const wedge=`M${svgXY(outerTop.start)} L${svgXY(outerTop.end)} L${svgXY(outerBottom.end)} L${svgXY(outerBottom.start)}Z`;
  const front=projectPrism(.403),back=projectPrism(-.403);
  const frontOutline=`M${svgXY(front[0])} L${svgXY(front[1])} L${svgXY(front[2])}Z`;
  const sideOutline=`M${svgXY(front[0])} L${svgXY(front[2])} L${svgXY(back[2])} L${svgXY(back[0])}Z`;
  const guide=[],selected=[],outputGradients=[];
  for(let i=0;i<PORT_Y.length;i++){
    const ray=rays[PORT_WAVELENGTHS[i]],d=svgCurve(outputControls(plan,i,(1-2*PORT_Y[i])*360/140)),c=hex(ray.hue),[x,y]=svgPoint(ray.point);
    guide.push(`<path data-route="${i}" d="${d}" stroke="${c}"/>`);
    const gradId=`op-transmitted-${i}`,endX=svgPoint([2.22,0])[0];
    outputGradients.push(`<linearGradient id="${gradId}" gradientUnits="userSpaceOnUse" x1="${fmt(x)}" y1="0" x2="${fmt(endX)}" y2="0"><stop stop-color="${c}" stop-opacity=".98"/><stop offset=".25" stop-color="${c}" stop-opacity=".94"/><stop offset="1" stop-color="${c}" stop-opacity=".48"/></linearGradient>`);
    const stroke=`url(#${gradId})`;
    selected.push(`<path data-route="${i}" d="${d}" stroke="${stroke}" stroke-width="12" opacity=".25" filter="url(#op-beam-soft)"/><path data-route="${i}" d="${d}" stroke="${stroke}" stroke-width="5.1" opacity=".52"/><path data-route="${i}" d="${d}" stroke="${stroke}" stroke-width="2.4"/><circle data-route="${i}" cx="${fmt(x)}" cy="${fmt(y)}" r="2.1" fill="${c}" stroke="none"/>`);
  }
  return `<svg class="op-fallback" viewBox="0 0 700 360" preserveAspectRatio="none" aria-hidden="true"><defs><linearGradient id="op-glass" x2="1" y2="1"><stop stop-color="#e2e9e9"/><stop offset=".24" stop-color="#60767c"/><stop offset=".55" stop-color="#303b43"/><stop offset=".98" stop-color="#9894b0"/></linearGradient><linearGradient id="selector-glass" x1="0" y1=".7" x2="1" y2=".3"><stop stop-color="#7788a5" stop-opacity=".48"/><stop offset=".22" stop-color="#d4efe9" stop-opacity=".75"/><stop offset=".33" stop-color="#9ac2ca" stop-opacity=".27"/><stop offset=".7" stop-color="#7782ae" stop-opacity=".26"/><stop offset=".93" stop-color="#d6c8f0" stop-opacity=".65"/><stop offset="1" stop-color="#b1c4cf" stop-opacity=".4"/></linearGradient><filter id="op-beam-soft" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="2.4"/></filter><linearGradient id="op-side" x2="1" y2="0.3"><stop stop-color="#5d8491"/><stop offset=".44" stop-color="#a2d5d7"/><stop offset="1" stop-color="#30374e"/></linearGradient>${gradient}${outputGradients.join("")}</defs>
   <path d="${sideOutline}" stroke="#aac8cb" stroke-width="1" fill="url(#op-side)"/><path d="${frontOutline}" stroke="#bbccd0" stroke-width="1.2" fill="url(#op-glass)"/>
   <path d="${incident}" fill="none" stroke="#fffdf7" stroke-width="11" opacity=".24" filter="url(#op-beam-soft)"/><path d="${incident}" fill="none" stroke="#fffdf7" stroke-width="3.4" opacity=".92"/>
   <path d="${wedge}" fill="url(#op-fan-continuous)" opacity=".40" filter="url(#op-beam-soft)"/><path class="op-spectrum" d="${wedge}" fill="url(#op-fan-continuous)" opacity=".83"/><path d="${wedge}" fill="url(#op-fan-entry)" opacity=".85"/>
   <g transform="matrix(1 0 ${fmt(skew)} 1 ${fmt(-skew*cy)} 0)"><ellipse cx="${fmt(cx)}" cy="${fmt(cy)}" rx="${fmt(rx)}" ry="${fmt(ry)}" fill="url(#selector-glass)" stroke="#d5dbe2" stroke-width="1.9"/></g>
   <g class="op-guides" fill="none" stroke-width="1" stroke-dasharray="2 3" stroke-linecap="round" opacity=".25">${guide.join("")}</g>
   <g class="op-out-routes" fill="none" stroke-linecap="round">${selected.join("")}</g>
  </svg>`;
}
