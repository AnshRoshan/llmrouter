import * as T from 'three';
import { PRISM, HUES as hues, PORT_WAVELENGTHS as selectedWavelength, PORT_Y as portY, BEAM_Z, opticalPlan, outputControls } from './optics.js';
(() => {
 const root=document.querySelector('#routing-optic'); if(!root) return;
 const $=s=>root.querySelector(s), stage=$('.op-stage'), canvas=$('canvas'), ports=[...root.querySelectorAll('.op-port')], reduced=matchMedia('(prefers-reduced-motion: reduce)');
 const samples=[['Frontier','gpt-frontier-class','OpenAI'],['Opus','claude-opus-class','Anthropic'],['Legacy','gpt-legacy-class','OpenAI'],['Sonnet','claude-sonnet-class','Anthropic'],['Mini','gpt-mini-class','OpenAI'],['Haiku','claude-haiku-class','Anthropic']];const DEFAULT=3;let sel=DEFAULT,route=null,refresh=()=>{},draw=()=>{},isPaused=reduced.matches;
 const update=(m,b)=>{
  let i=DEFAULT;if(m){i=samples.findIndex(x=>x[1]===m&&x[2].toLowerCase()===b.toLowerCase());if(i<0)i=samples.findIndex(x=>x[1]===m);if(i<0)i=/haiku/i.test(m)?5:/mini|small/i.test(m)?4:/opus/i.test(m)?1:/legacy/i.test(m)?2:/claude|anthropic/i.test(m+' '+b)?3:0}
  sel=i;root.dataset.route=String(i);route=m?[m,b]:null;
  ports.forEach((p,n)=>{let [short,long,provider]=samples[n];if(m&&n===i){long=m;provider=b;short=samples.find(x=>x[1]===m)?.[0]||m.replace(/-class$/,'')}p.classList.toggle('chosen',i===n);p.querySelector('b').textContent=short;p.querySelector('span').textContent=provider;p.title=long+' / '+provider;p.setAttribute('aria-label',(i===n?'Selected: ':'Candidate: ')+long+' on '+provider)});
  $('.op-sr').textContent=(m?'Playground decision: ':'Illustration: ')+'Gateway request, LLM Router, then '+(m||samples[DEFAULT][1])+' on '+(b||samples[DEFAULT][2])+'. White input refracts into a continuous fan of seven symbolic wavelength paths; the illustrated Decision selector carries one color to its model and backend while the others fade. Dotted paths are other possible destinations, not active requests. Dispersion is exaggerated for legibility, not a physical filter simulation. Routing considers cache reuse, cost, quality and latency. No provider calls.';
  $('.op-caption').textContent=m?'Local selection · '+m+' / '+b:'Illustrative route · no provider calls';refresh();draw()
 };
 window.route3DSetSelected=(model,backend)=>{if(typeof model==='string'&&model)update(model,String(backend||'Backend'))};window.route3DReset=()=>update(null,'');
 let renderer;try{renderer=new T.WebGLRenderer({canvas,alpha:true,antialias:true,powerPreference:'low-power',premultipliedAlpha:true})}catch(_){root.dataset.optic='fallback';$('.op-motion').hidden=true;update(null,'');return}
 renderer.setClearColor(0x151617,0);renderer.setPixelRatio(Math.min(devicePixelRatio,1.6));renderer.outputColorSpace=T.SRGBColorSpace;renderer.toneMapping=T.ACESFilmicToneMapping;renderer.toneMappingExposure=1.06;
 const sc=new T.Scene(), camera=new T.OrthographicCamera(-5,5,2.7,-2.7,.01,40);camera.position.set(0,0,12);camera.lookAt(0,0,0);
 const vec=(x,y,z)=>new T.Vector3(x,y,z), color=c=>new T.Color(c);
 const glassGroup=new T.Group();sc.add(glassGroup);glassGroup.position.set(...PRISM.position);glassGroup.scale.setScalar(PRISM.scale);glassGroup.rotation.set(...PRISM.rotation,'YXZ');
 // Handmade high-dynamic-range studio environment: a cool cyclorama, two broad rectangular
 // softboxes and one slender violet practical. Analytic panorama contains no external image.
 const W=256,H=128,raw=new Float32Array(W*H*4);const lob=(a,b,s,t)=>Math.exp(-a*a/s/s-b*b/t/t);
 for(let y=0;y<H;y++)for(let x=0;x<W;x++){let u=x/W,v=y/H,k=(y*W+x)*4,dx=c=>Math.min(Math.abs(u-c),1-Math.abs(u-c)),aa=lob(dx(.53),v-.74,.055,.16),bb=lob(dx(.85),v-.57,.075,.25),cc=lob(dx(.24),v-.66,.018,.2),dd=lob(dx(.08),v-.24,.20,.08);raw[k]=.040+aa*3.3+bb*1.7+cc*4.3+dd*.36;raw[k+1]=.056+aa*4.5+bb*1.15+cc*5.4+dd*.32;raw[k+2]=.084+aa*4.6+bb*3.2+cc*4.1+dd*.53;raw[k+3]=1}
 const envTex=new T.DataTexture(raw,W,H,T.RGBAFormat,T.FloatType);envTex.mapping=T.EquirectangularReflectionMapping;envTex.needsUpdate=true;const pm=new T.PMREMGenerator(renderer),env=pm.fromEquirectangular(envTex);sc.environment=env.texture;pm.dispose();envTex.dispose();
 sc.add(new T.HemisphereLight(0xdcfbff,0x152131,1.4));const lk=new T.DirectionalLight(0xc9f5ff,2.5);lk.position.set(-2,5,4);sc.add(lk);const edge=new T.DirectionalLight(0xa0a8ff,1.9);edge.position.set(5,-2,2);sc.add(edge);
 const outline=PRISM.outline;
 function shape(){const s=new T.Shape(); s.moveTo(...outline[0]);s.lineTo(...outline[1]);s.lineTo(...outline[2]);s.closePath();return s}
 const geom=new T.ExtrudeGeometry(shape(),{depth:.67,bevelEnabled:true,bevelSegments:4,steps:1,bevelSize:.060,bevelThickness:.057,curveSegments:1});geom.translate(0,0,-.335);
 const body=new T.MeshPhysicalMaterial({color:0x91c1cd,metalness:.17,roughness:.12,clearcoat:1,clearcoatRoughness:.065,ior:1.53,iridescence:.82,iridescenceIOR:1.49,iridescenceThicknessRange:[140,550],envMapIntensity:1.75,transmission:.24,thickness:1.0,attenuationColor:color(0x628d9e),attenuationDistance:1.1});
 glassGroup.add(new T.Mesh(geom,body));
 // The polished front cut has optical-coating interference and broad studio reflections.
 // All cut faces remain real bevelled PBR geometry; this bounded surface models a
 // deposited dichroic film, not a screen-space bitmap.
 const coating=new T.ShaderMaterial({uniforms:{time:{value:0},look:{value:new T.Vector2()}},side:T.DoubleSide,vertexShader:`
 varying vec3 lp;varying vec3 norm;varying vec3 eye;void main(){lp=position;vec4 mv=modelViewMatrix*vec4(position,1.);norm=normalize(normalMatrix*normal);eye=normalize(-mv.xyz);gl_Position=projectionMatrix*mv;}`,
 fragmentShader:`precision highp float;varying vec3 lp;varying vec3 norm;varying vec3 eye;uniform vec2 look;uniform float time;
 float ribbon(float s,float at,float w){return exp(-pow((s-at)/w,2.));}
 void main(){vec2 p=lp.xy;float s=p.x*.69+p.y*.40+look.x*.035;float k=.5+.5*p.y/1.32;
 vec3 deep=mix(vec3(.036,.049,.063),vec3(.17,.22,.235),k*.8);deep+=vec3(.025,.042,.060)*(1.+p.x);
 float bank=smoothstep(-.20,.64,-p.x+.13*p.y);deep=mix(deep,vec3(.2,.30,.33),bank*.54);
 float r=ribbon(s,-.46,.18);deep+=vec3(.19,.36,.34)*r;
 float ir=ribbon(s,-.31,.047)+.45*ribbon(s,-.27,.026);deep+=vec3(.43,.53,.39)*ir;
 deep+=ribbon(s,-.19,.077)*vec3(.28,.18,.31)+ribbon(s,.33,.26)*vec3(.028,.063,.099);
 float cut=smoothstep(.015,.035,p.x+.64*p.y-.19);deep=mix(deep,deep*vec3(.58,.64,.76)+vec3(.013,.019,.032),cut*.65);
 float hair=.5+.5*sin((s+sin(p.y*.92)*.003)*390.);deep+=vec3(.06,.085,.086)*hair*r*.5;
 float f=pow(1.-abs(dot(normalize(norm),normalize(eye))),2.);deep+=f*vec3(.42,.72,.78);
 // Multiple internal reflections of the cut edges, tapering by depth.
 float d=p.x*.89-p.y*.47;float a=ribbon(d,.30,.045),b=ribbon(d,.43,.095),c=ribbon(d,-.76,.08);
 deep+=a*vec3(.10,.14,.14)+b*vec3(.04,.09,.12)+c*vec3(.03,.12,.14);
 float diag=smoothstep(-.035,.012,p.x+.92*p.y+.15);
 deep=mix(deep,deep*.73+vec3(.015,.033,.04),diag*.58);
 float shadow=ribbon(p.x-.66*p.y,.20,.47);deep=mix(deep,deep*vec3(.70,.87,.99),shadow*.54);
 // The separately traced optical surface supplies the actual visible beam;
 // do not paint independent rays into this glass material.
 float wave=.42+.58*sin(time*.96);deep+=ribbon(s+.38-wave*.06,0.,.082)*vec3(.025,.034,.044);gl_FragColor=vec4(deep,1.);}`});
 const face=new T.Mesh(new T.ShapeGeometry(shape()),coating);face.position.z=.398;glassGroup.add(face);
 // A separately polished lateral facet: its crystal depth (z) refracts the
 // rear bevel and studio strips. This makes the side read as glass, not paint.
 const sg=new T.BufferGeometry();const top=outline[0],tip=outline[2];const ex=.062,ey=.040;
 const vertices=[top[0]+ex,top[1]+ey,.337,tip[0]+ex,tip[1]+ey,.337,tip[0]+ex,tip[1]+ey,-.337,top[0]+ex,top[1]+ey,-.337];
 sg.setAttribute('position',new T.Float32BufferAttribute(vertices,3));sg.setIndex([0,1,2,0,2,3]);sg.computeVertexNormals();
 const lateral=new T.ShaderMaterial({side:T.DoubleSide,vertexShader:`varying vec3 pos;void main(){pos=position;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,fragmentShader:`precision highp float;varying vec3 pos;float strip(float x,float c,float w){return exp(-pow((x-c)/w,2.));}void main(){float z=pos.z/.67+.5;float h=(pos.y+.66)/1.98;float k=z+.25*h;
 vec3 v=mix(vec3(.044,.097,.14),vec3(.25,.47,.52),h*.60+.12);
 v+=vec3(.20,.29,.27)*strip(k,.20,.095)+vec3(.14,.18,.28)*strip(k,.51,.24);
 v+=vec3(.33,.44,.40)*strip(k,.97,.06)+vec3(.06,.15,.18)*strip(k,.85,.16);
 v+=vec3(.19,.15,.22)*strip(h-.39*z,.47,.041)+vec3(.18,.24,.24)*strip(h-.39*z,.34,.025);
 v+=vec3(.15,.17,.14)*strip(h+.16*z,.92,.17);v+=vec3(.30,.30,.26)*strip(z,.013,.017);
 gl_FragColor=vec4(v,1.);}`});glassGroup.add(new T.Mesh(sg,lateral));

 function polyline(points,shade,opacity=1,group=sc){const g=new T.BufferGeometry().setFromPoints(points);const l=new T.Line(g,new T.LineBasicMaterial({color:shade,transparent:opacity!==1,opacity,depthWrite:false}));group.add(l);return l}
 // Pencil-thin silvered perimeter and distinctive gasket behind the glass.
 const A=outline.map(p=>vec(p[0],p[1],.403));polyline([...A,A[0]],0xabdbd6,.85,glassGroup);
 for(const z of [-.41,-.49]){const p=outline.map(v=>vec(v[0]*.996,v[1]*.996,z));polyline([...p,p[0]],z<-.45?0x738b99:0xadd4d4,.85,glassGroup)}
 const rear=new T.ExtrudeGeometry(shape(),{depth:.09,bevelEnabled:true,bevelSegments:3,steps:1,bevelSize:.038,bevelThickness:.028});rear.translate(0,0,-.52);const metal=new T.MeshStandardMaterial({color:0x425362,metalness:.93,roughness:.20,envMapIntensity:1.6});const seat=new T.Mesh(rear,metal);seat.position.set(.018,-.024,-.13);glassGroup.add(seat);
 // Dark anodized retaining rails are broken by a fine brushed-silver reveal.
 for(let n=0;n<2;n++){
  const p=outline.map(v=>vec(v[0]*1.014+.018,v[1]*1.014-.024,-.655+n*.057));polyline([...p,p[0]],n?0x90a5ae:0x65868f,.80,glassGroup);
 }
 // Engraved index marks in the machined rear rail, tucked into the silhouette.
 for(let n=1;n<27;n++){const t=n/28, x=top[0]+(tip[0]-top[0])*t+.020,y=top[1]+(tip[1]-top[1])*t-.021;
 polyline([vec(x+.024,y+.014,-.650),vec(x+.024,y+.014,-.650+(n%4===0?.050:.025))],0x8fa4ae,.68,glassGroup)}

 // Fixed projected-plane optics share the actual original prism transform.
 // A white finite-width band refracts at its projected entrance and exit;
 // the transparent selector is centered on the central wavelength crossing.
 const plan=opticalPlan(),optical=plan.lens;
 const glowMat=(c,opacity)=>new T.MeshBasicMaterial({color:c,transparent:true,opacity,blending:T.AdditiveBlending,depthWrite:false,toneMapped:false});
 const field=new T.Group();sc.add(field);
 const at=(p,z=BEAM_Z)=>vec(p[0],p[1],z);
 const line=(a,b)=>new T.LineCurve3(at(a),at(b));
 const curve=ps=>new T.CubicBezierCurve3(...ps.map(p=>at(p)));

 // A single tapered optical ribbon, sampled along the actual path. Its
 // Gaussian core and soft, finite envelope replace thin independent tubes.
 function makeBeam(c,hue,width,strength,order,taper){
  const positions=[],uv=[],indices=[],n=48;
  for(let i=0;i<=n;i++){
   const t=i/n,p=c.getPoint(t),d=c.getTangent(t),side=vec(-d.y,d.x,0).normalize();
   const w=width*(taper?1.15-.55*t+.22*Math.sin(Math.PI*t):.88+.12*Math.sin(Math.PI*t));
   for(const sign of [-1,1]){
    const q=p.clone().addScaledVector(side,w*sign);positions.push(q.x,q.y,q.z);uv.push(t,(sign+1)*.5);
   }
   if(i<n){const k=i*2;indices.push(k,k+1,k+2,k+1,k+3,k+2)}
  }
  const g=new T.BufferGeometry();g.setAttribute('position',new T.Float32BufferAttribute(positions,3));g.setAttribute('uv',new T.Float32BufferAttribute(uv,2));g.setIndex(indices);
  const mat=new T.ShaderMaterial({uniforms:{shade:{value:color(hue).convertLinearToSRGB()},strength:{value:strength},outputBeam:{value:taper?1:0}},side:T.DoubleSide,transparent:true,depthWrite:false,blending:T.AdditiveBlending,toneMapped:false,
   vertexShader:`varying vec2 q;void main(){q=uv;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
   fragmentShader:`precision mediump float;varying vec2 q;uniform vec3 shade;uniform float strength,outputBeam;
    void main(){float y=abs(q.y*2.-1.);float core=exp(-pow(y*mix(3.3,2.55,outputBeam),2.));float halo=exp(-pow(y*mix(1.65,1.28,outputBeam),2.))*(1.-smoothstep(.72,1.,y));
     float decay=mix(1.,1.-.52*smoothstep(.18,1.,q.x),outputBeam);float alpha=(mix(.9,.73,outputBeam)*core+mix(.27,.40,outputBeam)*halo)*strength*decay;
     gl_FragColor=vec4(shade,clamp(alpha,0.,1.));}`});
  const mesh=new T.Mesh(g,mat);mesh.renderOrder=order;field.add(mesh);return {c,mesh,mat}
 }
 // Connect each adjacent traced wavelength with indexed triangles. Colors
 // interpolate across one surface; the outer rails feather to zero alpha.
 // Non-selected paths attenuate at the decision plane, not beyond it.
 function makeFan(halo=false){
  const pos=[],uv=[],cols=[],indices=[],rails=plan.rails,n=rails.length;
  rails.forEach((rail,i)=>{
   const c=color(rail.hue).convertLinearToSRGB();
   for(const [t,p] of [[0,rail.start],[1,rail.end]]){
    const anchor=t?plan.lens.center:plan.rays[3].exit.point,spread=halo?(t?1.20:1.12):1;
    pos.push(anchor[0]+(p[0]-anchor[0])*spread,anchor[1]+(p[1]-anchor[1])*spread,BEAM_Z);uv.push(t,i/(n-1));cols.push(c.r,c.g,c.b);
   }
   if(i<n-1){const k=i*2;indices.push(k,k+1,k+2,k+1,k+3,k+2)}
  });
  const g=new T.BufferGeometry();g.setAttribute('position',new T.Float32BufferAttribute(pos,3));g.setAttribute('uv',new T.Float32BufferAttribute(uv,2));g.setAttribute('spectralColor',new T.Float32BufferAttribute(cols,3));g.setIndex(indices);
  const mat=new T.ShaderMaterial({uniforms:{strength:{value:.68},chosen:{value:.5},travel:{value:-1},pulse:{value:0},haze:{value:halo?1:0}},side:T.DoubleSide,transparent:true,depthWrite:false,blending:T.AdditiveBlending,toneMapped:false,
   vertexShader:`attribute vec3 spectralColor;varying vec3 spectrum;varying vec2 q;void main(){spectrum=spectralColor;q=uv;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
   fragmentShader:`precision mediump float;varying vec3 spectrum;varying vec2 q;uniform float strength,chosen,travel,pulse,haze;
    void main(){float edges=smoothstep(0.,.14,q.y)*(1.-smoothstep(.86,1.,q.y));
     float dist=(q.y-chosen)*18.;float picked=exp(-dist*dist);float approach=smoothstep(.72,1.,q.x);
     float attenuation=mix(1.,.53+.47*picked,approach);
     float trail=(q.x-travel)*10.;float lightFront=exp(-trail*trail)*pulse;
     vec3 saturated=clamp((spectrum-.5)*1.40+.5,0.,1.);
     vec3 hue=mix(vec3(1.,.99,.97),saturated,smoothstep(0.,.17,q.x));
     float alpha=edges*attenuation*mix(.64+.16*lightFront,.15+.12*lightFront,haze)*strength;
     alpha+=edges*picked*approach*.13*(1.-haze);
     gl_FragColor=vec4(hue,clamp(alpha,0.,.78));}`});
  const mesh=new T.Mesh(g,mat);mesh.renderOrder=halo?2:3;field.add(mesh);return mesh
 }
 let routes=[],inputTravel=null,inside=null,fan=null,fanGlow=null,marker=null,trails=[],guides=[],t=0,last=0,raf=0,inView=true,dirty=true;
 const pointer={x:0,y:0,dx:0,dy:0};
 function mist(){const c=document.createElement('canvas');c.width=c.height=64;const ctx=c.getContext('2d'),g=ctx.createRadialGradient(32,32,0,32,32,31);g.addColorStop(0,'rgba(255,255,255,1)');g.addColorStop(.12,'rgba(255,255,255,.85)');g.addColorStop(.37,'rgba(255,255,255,.20)');g.addColorStop(1,'rgba(255,255,255,0)');ctx.fillStyle=g;ctx.fillRect(0,0,64,64);return new T.CanvasTexture(c)}const soft=mist();
 function dot(c,s,grp=field){const sp=new T.Sprite(new T.SpriteMaterial({map:soft,color:c,transparent:true,depthWrite:false,toneMapped:false,blending:T.AdditiveBlending}));sp.scale.set(s,s,1);grp.add(sp);return sp}
 function ground(x,y,sx,sy,c,a){let o=dot(c,sx,sc);o.position.set(x,y,-.9);o.scale.set(sx,sy,1);o.material.opacity=a;return o}
 ground(-2.05,-.84,3.02,.28,0xb7d2d7,.17);ground(-1.99,-.81,2.24,.11,0xaed4cc,.20);
 ground(.95,-1.22,1.05,.19,0xb1c4d8,.19);ground(-1.6,.06,4.2,2.4,0xb3b8be,.04);

 // One physical selector plane, set by the prism exit-face tangent and
 // central traced ray. An orthogonal transverse axis reveals polished glass
 // to the camera without moving the seven exact beam intersections.
 const iris=new T.Group();sc.add(iris);iris.position.copy(at(optical.center));
 // The lens's actual major axis is exactly the projected exit-face tangent.
 const majorAxis=at(optical.tangent,0);
 const lensAcross=vec(optical.normal[0]*optical.acrossXY,optical.normal[1]*optical.acrossXY,Math.sqrt(1-optical.acrossXY**2)).normalize();
 const metalMat=new T.MeshStandardMaterial({color:0xc5c5cc,metalness:.92,roughness:.18,envMapIntensity:1.5});
 const pt=(n,r=1)=>majorAxis.clone().multiplyScalar(optical.major*r*Math.sin(n)).addScaledVector(lensAcross,optical.minor*r*Math.cos(n));
 const points=Array.from({length:100},(_,i)=>pt(i*Math.PI*2/100));
 const rim=new T.Mesh(new T.TubeGeometry(new T.CatmullRomCurve3(points,true),100,.019,7,true),metalMat);iris.add(rim);
 const rings=12,slices=96,vv=[],uu=[],ii=[];
 for(let j=0;j<=rings;j++){let r=j/rings;for(let i=0;i<=slices;i++){let an=i*Math.PI*2/slices,q=pt(an,r);vv.push(q.x,q.y,q.z);uu.push(.5+.5*r*Math.cos(an),.5+.5*r*Math.sin(an));if(i<slices&&j<rings){let k=j*(slices+1)+i;ii.push(k,k+1,k+slices+1,k+1,k+slices+2,k+slices+1)}}}
 const lensGeo=new T.BufferGeometry();lensGeo.setAttribute('position',new T.Float32BufferAttribute(vv,3));lensGeo.setAttribute('uv',new T.Float32BufferAttribute(uu,2));lensGeo.setIndex(ii);lensGeo.computeVertexNormals();
 // Polished glass shading, with no second ring or opaque filter box.
 const lensMat=new T.ShaderMaterial({uniforms:{signal:{value:0},pick:{value:0},chosen:{value:new T.Color(hues[3]).convertLinearToSRGB()}},side:T.DoubleSide,transparent:true,depthWrite:false,vertexShader:`varying vec2 v;void main(){v=uv*2.-1.;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,fragmentShader:`precision mediump float;varying vec2 v;uniform float signal,pick;uniform vec3 chosen;
 float ribbon(float x,float w){float n=x/w;return exp(-n*n);}
 void main(){float r=length(v),edge=smoothstep(.73,1.,r);float a=v.x+.34*v.y+.12*v.y*v.y;
 float sw=ribbon(a+.34,.26),spec=ribbon(a+.60,.045),b=ribbon(a-.54,.16);float arc=ribbon(r-.96,.045);
 vec3 sky=mix(vec3(.20,.34,.42),vec3(.45,.42,.57),.5+.5*v.y);
 vec3 col=sky+vec3(.32,.36,.36)*sw+vec3(.82,.84,.81)*spec+vec3(.23,.23,.42)*b;
 col+=vec3(.30,.36,.40)*arc+vec3(.26,.27,.26)*edge;
 float response=ribbon(v.y-pick,.055)*signal;col+=chosen*.40*response;
 float alpha=.09+.27*edge+.14*sw+.24*spec+.12*arc+.09*b+.10*response;
 gl_FragColor=vec4(col,clamp(alpha,0.,.87));}`});
 const pane=new T.Mesh(lensGeo,lensMat);pane.renderOrder=4;iris.add(pane);
 const shuttle=new T.Group();iris.add(shuttle);
 const pickHalo=dot(hues[3],.18,shuttle);pickHalo.position.z=.029;pickHalo.material.opacity=.68;pickHalo.renderOrder=6;
 const pickCore=new T.Mesh(new T.SphereGeometry(.021,12,8),glowMat(hues[3],.96));pickCore.position.z=.029;pickCore.renderOrder=6;shuttle.add(pickCore);
 function placeSelection(w){
  const ray=plan.rays[w];shuttle.position.set(ray.point[0]-optical.center[0],ray.point[1]-optical.center[1],0);
  pickCore.material.color.setHex(hues[w]);pickHalo.material.color.setHex(hues[w]);
  lensMat.uniforms.chosen.value.setHex(hues[w]).convertLinearToSRGB();lensMat.uniforms.pick.value=ray.along/optical.major;
 }
 function resetField(){
  for(const o of [...field.children]){field.remove(o);o.geometry?.dispose();o.material?.dispose()}routes=[];guides=[];
  const hh=camera.top,Y=q=>hh*(1-2*q);
  const incoming=line(plan.source,plan.entrance.point),through=line(plan.entrance.point,plan.rays[3].exit.point);
  makeBeam(incoming,0xfffcf4,.125,1,2,false);
  inside=makeBeam(through,0xfffcf4,.112,.82,2,false);
  inputTravel=new T.CurvePath();inputTravel.add(incoming);inputTravel.add(through);
  fanGlow=makeFan(true);fan=makeFan();
  for(let i=0;i<samples.length;i++){
   const w=selectedWavelength[i],c=curve(outputControls(plan,i,Y(portY[i])));
   routes.push(makeBeam(c,hues[w],.168,.94,5,true));
   const gg=new T.BufferGeometry().setFromPoints(c.getPoints(36)),lm=new T.LineDashedMaterial({color:hues[w],transparent:true,opacity:.23,dashSize:.042,gapSize:.055,depthWrite:false,toneMapped:false}),guide=new T.Line(gg,lm);
   guide.computeLineDistances();guide.renderOrder=5;field.add(guide);guides.push(guide);
  }
  marker=dot(0xfffcf4,.17);marker.renderOrder=7;
  trails=Array.from({length:6},(_,i)=>{let m=dot(0xfffcf4,.11-i*.007);m.material.opacity=(1-i/7)*.38;m.renderOrder=7;return m});
  for(let n=0;n<27;n++){let x=-4.67+n*.27,y=-hh*.83;polyline([vec(x,y,-.8),vec(x,y+(n%5===0?.045:.018),-.8)],0x939598,n%5===0?.22:.14,field)}
  refresh();
 }
 refresh=()=>{
  const chosen=selectedWavelength[sel];
  routes.forEach((p,i)=>{p.mesh.visible=i===sel;guides[i].visible=i!==sel});
  for(const surface of [fan,fanGlow])if(surface)surface.material.uniforms.chosen.value=(chosen+1)/(plan.rails.length-1);
  placeSelection(chosen);dirty=true;
 };
 function render(time,advance){
  if(!stage.clientWidth||!stage.clientHeight)return;
  if(advance){let dt=last?Math.min((time-last)/1000,.1):0;t+=dt;pointer.x+=(pointer.dx-pointer.x)*.045;pointer.y+=(pointer.dy-pointer.y)*.045}last=time;
  // Reflections can respond to the pointer without rotating the real prism
  // away from its traced entrance, exit and selector geometry.
  coating.uniforms.look.value.set(pointer.x,pointer.y);coating.uniforms.time.value=t;
  const p=(t/4.9+.075)%1,c=selectedWavelength[sel],clamp=x=>Math.max(0,Math.min(1,x)),ease=x=>x*x*(3-2*x),pulse=(x,a,b)=>x<a||x>b?0:Math.sin((x-a)/(b-a)*Math.PI)**2;
  const meet=pulse(p,.635,.81),emitted=pulse(p,.735,.97),fanPulse=pulse(p,.28,.73);
  lensMat.uniforms.signal.value=isPaused?.58:meet;
  pickHalo.scale.setScalar(.17+meet*.13);pickHalo.material.opacity=.47+meet*.40;
  const beamPhase=p<.292?'request':p<.686?'compare':p<.775?'decision':'route';
  if(root.dataset.phase!==beamPhase)root.dataset.phase=beamPhase;
  for(const surface of [fan,fanGlow])if(surface){
   surface.material.uniforms.strength.value=.94+.11*fanPulse;
   surface.material.uniforms.travel.value=clamp((p-.30)/.385);
   surface.material.uniforms.pulse.value=isPaused?0:fanPulse;
  }
  if(inside)inside.mat.uniforms.strength.value=.82+.10*pulse(p,.13,.33);
  if(routes[sel])routes[sel].mat.uniforms.strength.value=.88+.16*emitted;
  const mSpeed=x=>.32*x+.68*ease(x);
  const beamAt=(m,x)=>{if(!isPaused&&x>=0&&x<.30){m.visible=true;m.material.color.setHex(0xfffcf4);m.position.copy(inputTravel.getPoint(mSpeed(x/.30)));}else if(!isPaused&&x>=.730&&x<.980){m.visible=true;m.material.color.setHex(hues[c]);m.position.copy(routes[sel].c.getPoint(mSpeed((x-.730)/.250)));}else m.visible=false;};
  beamAt(marker,p);trails.forEach((m,j)=>beamAt(m,p-(j+1)*.0041));
  renderer.render(sc,camera);root.dataset.optic='ready';dirty=false;
 }
 function loop(now){raf=0;if(!inView||document.hidden)return;if(!isPaused||dirty)render(now,!isPaused);if(!isPaused)raf=requestAnimationFrame(loop)}
 draw=()=>{dirty=true;if(!raf&&inView&&!document.hidden)raf=requestAnimationFrame(loop)};
 function resize(){const w=stage.clientWidth,h=stage.clientHeight;if(!w||!h)return;camera.top=5*h/w;camera.bottom=-camera.top;camera.updateProjectionMatrix();const ratio=Math.min(devicePixelRatio,w<485?1.25:1.6);if(renderer.getPixelRatio()!==ratio)renderer.setPixelRatio(ratio);renderer.setSize(w,h,false);resetField();draw()}
 const btn=$('.op-motion');function setPaused(q){isPaused=q;btn.setAttribute('aria-pressed',String(q));btn.setAttribute('aria-label',q?'Play routing animation':'Pause routing animation');btn.title=btn.getAttribute('aria-label');btn.querySelector('path').setAttribute('d',q?'M5 3.5l6.7 4.5L5 12.5z':'M5 3.5v9M11 3.5v9');btn.querySelector('path').setAttribute('fill',q?'currentColor':'none');last=0;draw()}
 btn.addEventListener('click',()=>setPaused(!isPaused));reduced.addEventListener?.('change',e=>setPaused(e.matches));
 stage.addEventListener('pointermove',e=>{if(isPaused||e.pointerType==='touch')return;const r=stage.getBoundingClientRect();pointer.dx=(e.clientX-r.left)/r.width*2-1;pointer.dy=(e.clientY-r.top)/r.height*2-1},{passive:true});stage.addEventListener('pointerleave',()=>{pointer.dx=pointer.dy=0});
 new ResizeObserver(resize).observe(stage);new IntersectionObserver(([e])=>{inView=e.isIntersecting;if(inView){last=0;draw()}else if(raf){cancelAnimationFrame(raf);raf=0}}).observe(root);document.addEventListener('visibilitychange',()=>{if(!document.hidden){last=0;draw()}});canvas.addEventListener('webglcontextlost',e=>{e.preventDefault();inView=false;root.dataset.optic='fallback';btn.hidden=true});setPaused(isPaused);update(null,'');resize()
})();
