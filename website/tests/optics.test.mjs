import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { PRISM, ILLUSTRATIVE_INDICES, HUES, PORT_WAVELENGTHS, PORT_Y, projectPrism, refract, opticalPlan, outputControls, renderFallbackSvg } from "../../scripts/site-hero/optics.js";

const epsilon=1e-6;
const close=(a,b,message)=>assert.ok(Math.abs(a-b)<epsilon,message??`${a} != ${b}`);
const sub=(a,b)=>[a[0]-b[0],a[1]-b[1]];
const dot=(a,b)=>a[0]*b[0]+a[1]*b[1];
const cross=(a,b)=>a[0]*b[1]-a[1]*b[0];
const unit=v=>v.map(x=>x/Math.hypot(...v));
const onSegment=(point,a,b)=>{
 const d=sub(b,a),q=sub(point,a);
 close(cross(d,q),0,"ray intersects the declared prism edge");
 assert.ok(dot(d,q)>=-epsilon&&dot(d,q)<=dot(d,d)+epsilon);
};

test("illustration projects exactly the existing 3D YXZ prism, not arbitrary beam anchors",()=>{
 assert.deepEqual(PRISM.outline,[[-.14,1.32],[-1.07,-.83],[1.14,-.66]]);
 // Values independently checked against the actual Three.js Group world transform.
 const expected=[[-2.23206600518,1.29660719665],[-2.98481308291,-.45863726461],[-1.28993466880,-.70739791914]];
 projectPrism().forEach((p,i)=>p.forEach((x,j)=>close(x,expected[i][j])));
 const front=projectPrism(.403);
 close(front[0][0],-2.45181138445);close(front[0][1],1.20656068770);
});

test("symbolic wavelengths obey projected Snell at entrance and exit, and all share one exit face",()=>{
 const p=opticalPlan();
 assert.equal(p.entrance.edge,0);
 onSegment(p.entrance.point,p.polygon[0],p.polygon[1]);
 assert.equal(p.rays.length,HUES.length);assert.equal(p.rays.length,7);
 ILLUSTRATIVE_INDICES.forEach((n,i)=>{
  const r=p.rays[i],exit=r.exit;
  assert.equal(exit.edge,2);
  onSegment(exit.point,p.polygon[2],p.polygon[0]);
  // Tangential direction magnitude times the medium's index is invariant.
  close(Math.abs(cross(p.incident,p.entrance.normal)),n*Math.abs(cross(r.inside,p.entrance.normal)));
  close(n*Math.abs(cross(r.inside,exit.normal)),Math.abs(cross(r.direction,exit.normal)));
  close(Math.hypot(...r.direction),1);assert.ok(r.direction[0]>0);
  assert.ok(dot(unit(sub(exit.point,p.entrance.point)),r.inside)>.999999);
 });
 assert.equal(refract(unit([.99,.1]),[0,-1],1.7,1),null,"total internal reflection is not emitted as a false path");
});

test("single selector is parallel to the actual exit face, centered on the green ray, all paths intersect its aperture in wavelength order",()=>{
 const p=opticalPlan(),lens=p.lens;
 close(Math.abs(dot(lens.tangent,unit(sub(p.polygon[0],p.polygon[2])))),1);
 assert.deepEqual(p.rays[3].point,lens.center);
 for(let i=0;i<p.rays.length;i++){
  const r=p.rays[i],delta=sub(r.point,lens.center);
  close(dot(delta,lens.normal),0);
  close(cross(unit(sub(r.point,r.exit.point)),r.direction),0);
  assert.ok(dot(sub(r.point,r.exit.point),r.direction)>0);
  assert.ok(Math.abs(r.along)<lens.major);
  if(i)assert.ok(p.rays[i-1].along>r.along,"ordered red-to-violet positions without crossing");
 }
 assert.equal(p.rails.length,9,"two feather boundaries and seven actual path rails");
 p.rays.forEach((r,i)=>{
  assert.deepEqual(p.rails[i+1].start,r.exit.point);
  assert.deepEqual(p.rails[i+1].end,r.point);
  assert.equal(p.rails[i+1].hue,r.hue);
 });
 assert.ok(dot(sub(p.rails[0].end,lens.center),lens.tangent)>p.rays[0].along);
 assert.ok(dot(sub(p.rails.at(-1).end,lens.center),lens.tangent)<p.rays.at(-1).along);
});

test("each possible model guide and selected output begin at the exact traced selector point",()=>{
 const p=opticalPlan();
 assert.deepEqual(PORT_WAVELENGTHS,[0,1,2,3,5,6]);
 PORT_Y.forEach((v,i)=>{
  const target=(1-2*v)*2.6,points=outputControls(p,i,target);
  assert.deepEqual(points[0],p.rays[PORT_WAVELENGTHS[i]].point);
  assert.deepEqual(points[3],[2.22,target]);
  close(cross(sub(points[1],points[0]),p.rays[PORT_WAVELENGTHS[i]].direction),0);
 });
});

test("the public SVG fallback is generated from the same optics, with continuous fan and six selected guides",()=>{
 const html=readFileSync(new URL("../index.html",import.meta.url),"utf8");
 const embedded=html.split("<!-- OPTIC FALLBACK START -->")[1].split("<!-- OPTIC FALLBACK END -->")[0].trim();
 assert.equal(embedded,renderFallbackSvg());
 assert.match(embedded,/id="op-fan-continuous"/);
 assert.match(embedded,/id="op-fan-entry"/);
 assert.match(embedded,/id="op-transmitted-3"[\s\S]*?stop-opacity=".48"/);
 assert.match(embedded,/class="op-spectrum"/);
 assert.equal((embedded.match(/<ellipse\b/g)??[]).length,1,"no extra filter ring");
 assert.match(html,/not a physical filter simulation/);
 const live=readFileSync(new URL("../../scripts/site-hero/hero.js",import.meta.url),"utf8");
 assert.match(live,/const majorAxis=at\(optical\.tangent,0\)/,"mesh major axis uses the tested exit-face tangent");
 // Existing playground and package install paths still use their own modules.
 assert.match(html,/<script type="module" src="demo\.js"><\/script>/);
});
