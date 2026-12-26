import * as T from 'three';
(() => {
 const root=document.querySelector('#routing-optic'); if(!root) return;
 const $=s=>root.querySelector(s), stage=$('.op-stage'), canvas=$('canvas'), ports=[...root.querySelectorAll('.op-port')], reduced=matchMedia('(prefers-reduced-motion: reduce)');
 const samples=[['Frontier','gpt-frontier-class','OpenAI'],['Opus','claude-opus-class','Anthropic'],['Legacy','gpt-legacy-class','OpenAI'],['Sonnet','claude-sonnet-class','Anthropic'],['Mini','gpt-mini-class','OpenAI'],['Haiku','claude-haiku-class','Anthropic']];const hues=[0xff756e,0xffb36b,0xfbe07c,0x89ecd0,0x66ddef,0x8fa9fc,0xcba1f6],selectedWavelength=[0,1,2,3,5,6],DEFAULT=3;let sel=DEFAULT,route=null,refresh=()=>{},draw=()=>{},isPaused=reduced.matches;
 const update=(m,b)=>{
  let i=DEFAULT;if(m){i=samples.findIndex(x=>x[1]===m&&x[2].toLowerCase()===b.toLowerCase());if(i<0)i=samples.findIndex(x=>x[1]===m);if(i<0)i=/haiku/i.test(m)?5:/mini|small/i.test(m)?4:/opus/i.test(m)?1:/legacy/i.test(m)?2:/claude|anthropic/i.test(m+' '+b)?3:0}
  sel=i;root.dataset.route=String(i);route=m?[m,b]:null;
  ports.forEach((p,n)=>{let [short,long,provider]=samples[n];if(m&&n===i){long=m;provider=b;short=samples.find(x=>x[1]===m)?.[0]||m.replace(/-class$/,'')}p.classList.toggle('chosen',i===n);p.querySelector('b').textContent=short;p.querySelector('span').textContent=provider;p.title=long+' / '+provider;p.setAttribute('aria-label',(i===n?'Selected: ':'Candidate: ')+long+' on '+provider)});
  $('.op-sr').textContent=(m?'Playground decision: ':'Illustration: ')+'Gateway request, LLM Router, then '+(m||samples[DEFAULT][1])+' on '+(b||samples[DEFAULT][2])+'. White input disperses into seven symbolic wavelengths; the Decision stage carries one selected color to its model and backend. Dotted paths are other possible model/backend destinations, not active requests. Routing considers cache reuse, cost, quality and latency. No provider calls.';
  $('.op-caption').textContent=m?'Local selection · '+m+' / '+b:'Illustrative route · no provider calls';refresh();draw()
 };
 window.route3DSetSelected=(model,backend)=>{if(typeof model==='string'&&model)update(model,String(backend||'Backend'))};window.route3DReset=()=>update(null,'');
 let renderer;try{renderer=new T.WebGLRenderer({canvas,alpha:true,antialias:true,powerPreference:'low-power',premultipliedAlpha:true})}catch(_){root.dataset.optic='fallback';$('.op-motion').hidden=true;update(null,'');return}
 renderer.setClearColor(0x151617,0);renderer.setPixelRatio(Math.min(devicePixelRatio,1.7));renderer.outputColorSpace=T.SRGBColorSpace;renderer.toneMapping=T.ACESFilmicToneMapping;renderer.toneMappingExposure=1.06;
 const sc=new T.Scene(), camera=new T.OrthographicCamera(-5,5,2.7,-2.7,.01,40);camera.position.set(0,0,12);camera.lookAt(0,0,0);
 const vec=(x,y,z)=>new T.Vector3(x,y,z), color=c=>new T.Color(c);
 const glassGroup=new T.Group();sc.add(glassGroup);glassGroup.position.set(-2.15,.09,0);glassGroup.scale.setScalar(.94);glassGroup.rotation.set(.24,-.64,-.20,'YXZ');
 // Handmade high-dynamic-range studio environment: a cool cyclorama, two broad rectangular
 // softboxes and one slender violet practical. Analytic panorama contains no external image.
 const W=256,H=128,raw=new Float32Array(W*H*4);const lob=(a,b,s,t)=>Math.exp(-a*a/s/s-b*b/t/t);
 for(let y=0;y<H;y++)for(let x=0;x<W;x++){let u=x/W,v=y/H,k=(y*W+x)*4,dx=c=>Math.min(Math.abs(u-c),1-Math.abs(u-c)),aa=lob(dx(.53),v-.74,.055,.16),bb=lob(dx(.85),v-.57,.075,.25),cc=lob(dx(.24),v-.66,.018,.2),dd=lob(dx(.08),v-.24,.20,.08);raw[k]=.040+aa*3.3+bb*1.7+cc*4.3+dd*.36;raw[k+1]=.056+aa*4.5+bb*1.15+cc*5.4+dd*.32;raw[k+2]=.084+aa*4.6+bb*3.2+cc*4.1+dd*.53;raw[k+3]=1}
 const envTex=new T.DataTexture(raw,W,H,T.RGBAFormat,T.FloatType);envTex.mapping=T.EquirectangularReflectionMapping;envTex.needsUpdate=true;const pm=new T.PMREMGenerator(renderer),env=pm.fromEquirectangular(envTex);sc.environment=env.texture;pm.dispose();envTex.dispose();
 sc.add(new T.HemisphereLight(0xdcfbff,0x152131,1.4));const lk=new T.DirectionalLight(0xc9f5ff,2.5);lk.position.set(-2,5,4);sc.add(lk);const edge=new T.DirectionalLight(0xa0a8ff,1.9);edge.position.set(5,-2,2);sc.add(edge);
 const outline=[[-.14,1.32],[-1.07,-.83],[1.14,-.66]];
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
 // Spectral caustic: fine rays open out only inside the optic. Their vanishing
 // point is exactly at the incident signal, so the material explains the split.
 float rt=clamp((p.x+.65)/1.60,0.,1.);float cy=-.095+.19*rt+.035*sin(rt*3.);
 float spread=.04+.35*rt;float v=(p.y-cy)/spread;
 float cone=exp(-v*v*1.7)*smoothstep(-.71,-.41,p.x)*(1.-smoothstep(.70,1.04,p.x));
 vec3 spectrum=.52+.48*cos(vec3(.00,2.1,4.2)+clamp(v,-1.,1.)*2.25+.32);
 deep+=cone*(vec3(.033,.042,.056)+spectrum*.15);
 float rays=pow(max(0.,cos(v*31.+rt*.9)),16.);deep+=rays*cone*spectrum*.16;
 float optical=ribbon(p.y,cy,.013+.016*rt);deep+=optical*cone*vec3(.53,.56,.56);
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

 // Four faint interior ray traces pass through the prism at distinct depths.
 for(let i=0;i<5;i++){let y=-.14+(i-2)*.035;polyline([vec(-.68,y-.11,.407+i*.0001),vec(.06,y+.04,.407+i*.0001),vec(.64,y+.095,.407+i*.0001)],i===2?0xe7f1f0:0xc0d1d0,i===2?.43:.12,glassGroup)}
 const glowMat=(c,opacity)=>new T.MeshBasicMaterial({color:c,transparent:true,opacity,blending:T.AdditiveBlending,depthWrite:false,toneMapped:false});

 const field=new T.Group();sc.add(field);
 function curve(ps){return new T.CubicBezierCurve3(...ps.map(p=>vec(...p)))}
 function thread(c,r,mat,n=48){let g=new T.TubeGeometry(c,n,r,6,false),m=new T.Mesh(g,mat);field.add(m);return m}
 function makeBeam(c,hue,core=.95,glow=.14,width=.015){const a=glowMat(hue,core),h=glowMat(hue,glow),v=glowMat(hue,glow*.45);return {c,center:thread(c,width,a),halo:thread(c,width*2.45,h),haze:thread(c,width*5.25,v)}}
 const line=(x,y,z,a,b,c)=>new T.LineCurve3(vec(x,y,z),vec(a,b,c));
 let routes=[],input=null,spectrum=[],marker=null,trails=[],guides=[],fanMarks=[],stopMarks=[],slits=[],railTop=null,railBottom=null,t=0,last=0,raf=0,inView=true,dirty=true;const pointer={x:0,y:0,dx:0,dy:0};
 function mist(){const c=document.createElement('canvas');c.width=c.height=64;const ctx=c.getContext('2d'),g=ctx.createRadialGradient(32,32,0,32,32,31);g.addColorStop(0,'rgba(255,255,255,1)');g.addColorStop(.12,'rgba(255,255,255,.85)');g.addColorStop(.37,'rgba(255,255,255,.20)');g.addColorStop(1,'rgba(255,255,255,0)');ctx.fillStyle=g;ctx.fillRect(0,0,64,64);return new T.CanvasTexture(c)}const soft=mist();
 function dot(c,s,grp=field){const sp=new T.Sprite(new T.SpriteMaterial({map:soft,color:c,transparent:true,depthWrite:false,toneMapped:false,blending:T.AdditiveBlending}));sp.scale.set(s,s,1);grp.add(sp);return sp}
 function ground(x,y,sx,sy,c,a){let o=dot(c,sx,sc);o.position.set(x,y,-.9);o.scale.set(sx,sy,1);o.material.opacity=a;return o}
 ground(-2.05,-.84,3.02,.28,0xb7d2d7,.17);ground(-1.99,-.81,2.24,.11,0xaed4cc,.20);
 ground(.86,-1.22,1.05,.19,0xb1c4d8,.19);ground(-1.6,.06,4.2,2.4,0xb3b8be,.04);

 // A free-standing, dichroic glass iris. Its face is cut in a biconvex
 // profile, not a solid wall. A polished, color-keyed collar catches one ray.
 const step=.405,sy=i=>(3-i)*step,lensH=1.44,lensLean=-.69,lensX=.90,lensFront=.15,px=y=>lensX+lensFront+lensLean*y/lensH;
 const iris=new T.Group();sc.add(iris);iris.position.set(lensX,0,0);
 const metalMat=new T.MeshStandardMaterial({color:0xc5c5cc,metalness:.92,roughness:.18,envMapIntensity:1.5});
 const pewter=new T.MeshStandardMaterial({color:0x798693,metalness:.82,roughness:.28,envMapIntensity:1.12});
 const front=vec(lensFront,0,.10);
 const pt=(n,r=1,z=0)=>vec(.42*r*Math.cos(n)+lensLean*r*Math.sin(n),lensH*r*Math.sin(n),z+.27*r*Math.cos(n));
 function rim(from,to,width,material,r=1,z=0,offset=front){
  const pts=Array.from({length:91},(_,i)=>pt(from+(to-from)*i/90,r,z).add(offset));
  const q=new T.CatmullRomCurve3(pts);const m=new T.Mesh(new T.TubeGeometry(q,100,width,7,false),material);iris.add(m);return m
 }
 // Shell as a shallow convex, fully transparent edge-coated optical element.
 const rings=17, slices=128, vv=[],uu=[],ii=[];
 for(let j=0;j<=rings;j++){let r=j/rings;for(let i=0;i<=slices;i++){let an=i*Math.PI*2/slices,q=pt(an,r,.28*(1-r*r)).add(front);vv.push(q.x,q.y,q.z);uu.push(.5+.5*r*Math.cos(an),.5+.5*r*Math.sin(an));if(i<slices&&j<rings){let k=j*(slices+1)+i;ii.push(k,k+1,k+slices+1,k+1,k+slices+2,k+slices+1)}}}
 const lensGeo=new T.BufferGeometry();lensGeo.setAttribute('position',new T.Float32BufferAttribute(vv,3));lensGeo.setAttribute('uv',new T.Float32BufferAttribute(uu,2));lensGeo.setIndex(ii);lensGeo.computeVertexNormals();
 const lensMat=new T.ShaderMaterial({uniforms:{tick:{value:0},signal:{value:0},pick:{value:0},chosen:{value:new T.Color(hues[3])}},side:T.DoubleSide,transparent:true,depthWrite:false,vertexShader:`varying vec2 v;void main(){v=uv*2.-1.;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,fragmentShader:`precision highp float;varying vec2 v;uniform float tick,signal,pick;uniform vec3 chosen;
 float ribbon(float x,float w){return exp(-pow(x/w,2.));}
 void main(){float r=length(v),e=smoothstep(.72,1.,r);float a=v.x+.42*v.y+.18*v.y*v.y;
 float sw=ribbon(a+.35,.28),spec=ribbon(a+.61,.045),b=ribbon(a-.53,.16);float arc=ribbon(r-.96,.042);
 vec3 sky=mix(vec3(.21,.36,.43),vec3(.47,.43,.59),.5+.5*v.y);
 vec3 col=sky+vec3(.33,.37,.37)*sw+vec3(.87,.88,.82)*spec+vec3(.23,.23,.42)*b;
 col+=vec3(.32,.38,.41)*arc+vec3(.27,.28,.27)*e;
 float response=ribbon(v.y-pick,.055)*signal;col+=chosen*.42*response;
 float alpha=.18+.23*e+.17*sw+.25*spec+.09*arc+.14*b+.12*response;
 gl_FragColor=vec4(col,clamp(alpha,0.,.92));}`});
 const pane=new T.Mesh(lensGeo,lensMat);pane.renderOrder=2;iris.add(pane);
 // One polished, silver-edged optic: the lens face and its single perimeter.
 rim(0,Math.PI*2,.024,metalMat,1,0,front);
 // A small illuminated point (not a second ring) marks the selected route.
 const shuttle=new T.Group();iris.add(shuttle);shuttle.position.set(lensFront,0,.47);
 const pickHalo=dot(hues[3],.21,shuttle);pickHalo.position.z=.003;pickHalo.material.opacity=.68;
 const pickCore=new T.Mesh(new T.SphereGeometry(.025,12,8),glowMat(hues[3],.96));shuttle.add(pickCore);
 let targetY=0,decisionY=0;
 function placeJaws(w){targetY=sy(w);if(isPaused)decisionY=targetY;shuttle.position.set(px(decisionY)-lensX,decisionY,.47);pickCore.material.color.setHex(hues[w]);pickHalo.material.color.setHex(hues[w]);lensMat.uniforms.chosen.value.setHex(hues[w]);lensMat.uniforms.pick.value=targetY/lensH;}
 const portY=[.13,.278,.426,.574,.722,.87];
 function resetField(){
  for(const o of [...field.children]){field.remove(o);o.geometry?.dispose();o.material?.dispose()}routes=[];spectrum=[];fanMarks=[];stopMarks=[];guides=[];
  const hh=camera.top,Y=q=>hh*(1-2*q);
  input=makeBeam(line(-4.72,-.36,.04,-2.33,-.025,.04),0xfffcf4,.98,.17,.015);
  // One white incident beam (the soft envelope is part of the same beam).
  // The fan has seven separate wavelengths in canonical red-to-violet order.
  for(let i=0;i<7;i++){
   const r=makeBeam(line(-2.27,-.025,.025,px(sy(i))-.025,sy(i),.025),hues[i],.86,.14,.0115);
   spectrum.push(r);const arrival=dot(hues[i],.13);arrival.position.set(px(sy(i))-.10,sy(i),.33);arrival.material.opacity=.28;stopMarks.push(arrival);
   const spark=dot(hues[i],.115);fanMarks.push(spark);
  }
  for(let i=0;i<samples.length;i++){
   const w=selectedWavelength[i],y=sy(w),target=Y(portY[i]),x=px(y);
   // Each candidate has a possible output guide, but only the selected one exists visually.
   let c=curve([[x,y,.025],[Math.min(x+.3,1.7),y,.025],[1.75,target,.04],[2.22,target,.04]]);
   routes.push(makeBeam(c,hues[w],.99,.22,.0155));
   const gg=new T.BufferGeometry().setFromPoints(c.getPoints(48)),lm=new T.LineDashedMaterial({color:hues[w],transparent:true,opacity:.34,dashSize:.042,gapSize:.045,depthWrite:false,toneMapped:false}),guide=new T.Line(gg,lm);guide.computeLineDistances();field.add(guide);guides.push(guide);
  }
  marker=dot(0xfffcf4,.218);trails=Array.from({length:9},(_,i)=>{let m=dot(0xfffcf4,.148-i*.006);m.material.opacity=(1-i/10)*.48;return m});
  for(let n=0;n<27;n++){let x=-4.67+n*.27,y=-hh*.83;polyline([vec(x,y,-.8),vec(x,y+(n%5===0?.045:.018),-.8)],0x939598,n%5===0?.22:.14,field)}
  refresh()
 }
 refresh=()=>{
  const chosen=selectedWavelength[sel];
  routes.forEach((p,i)=>{[p.center,p.halo,p.haze].forEach(o=>o.visible=i===sel);guides[i].visible=i!==sel;});
  stopMarks.forEach((m,i)=>{m.material.opacity=i===chosen?.90:.48;m.scale.setScalar(i===chosen?.19:.11)});
  placeJaws(chosen);dirty=true
 };
 function render(time,advance){
  if(!stage.clientWidth||!stage.clientHeight)return;
  if(advance){let dt=last?Math.min((time-last)/1000,.1):0;t+=dt;pointer.x+=(pointer.dx-pointer.x)*.045;pointer.y+=(pointer.dy-pointer.y)*.045}last=time;
  glassGroup.rotation.y=-.64+pointer.x*.06+(!isPaused?.022*Math.sin(t*.44):0);glassGroup.rotation.x=.24+pointer.y*.04;coating.uniforms.look.value.set(pointer.x,pointer.y);coating.uniforms.time.value=t;
  const p=(t/4.9+.075)%1, c=selectedWavelength[sel],clamp=x=>Math.max(0,Math.min(1,x)),ease=x=>x*x*(3-2*x),pulse=(x,a,b)=>x<a||x>b?0:Math.sin((x-a)/(b-a)*Math.PI)**2;
  decisionY+=isPaused?(targetY-decisionY):(targetY-decisionY)*.13;shuttle.position.set(px(decisionY)-lensX,decisionY,.47);
  const meet=pulse(p,.635,.81), emitted=pulse(p,.735,.97), fan=pulse(p,.28,.73);
  lensMat.uniforms.signal.value=isPaused?.58:meet;lensMat.uniforms.tick.value=t;
  pickHalo.scale.setScalar(.18+meet*.18);pickHalo.material.opacity=.52+meet*.43;
  const beamPhase=p<.292?'request':p<.686?'compare':p<.775?'decision':'route';
  if(root.dataset.phase!==beamPhase)root.dataset.phase=beamPhase;
  spectrum.forEach(r=>{r.center.material.opacity=.66+.29*fan;r.halo.material.opacity=.095+.13*fan;r.haze.material.opacity=.04+.06*fan});
  if(routes[sel]){routes[sel].center.material.opacity=.78+.22*emitted;routes[sel].halo.material.opacity=.13+.15*emitted;}
  const mSpeed=x=>.32*x+.68*ease(x);
  const beamAt=(m,x)=>{if(x>=0&&x<.30){m.visible=true;m.material.color.setHex(0xfffcf4);m.position.copy(input.c.getPoint(mSpeed(x/.30)));}else if(x>=.730&&x<.980){m.visible=true;m.material.color.setHex(hues[c]);m.position.copy(routes[sel].c.getPoint(mSpeed((x-.730)/.250)));}else m.visible=false;};
  beamAt(marker,p);trails.forEach((m,j)=>beamAt(m,p-(j+1)*.0037));

  // Pulse: white ingress, seven-way spectral front, then only one transmitted pulse.
  if(marker){fanMarks.forEach((sp,i)=>{let v=clamp((p-.30)/.385);sp.visible=p>=.30&&p<=.695;sp.position.copy(spectrum[i].c.getPoint(v));sp.scale.setScalar(.165+.055*Math.sin(v*Math.PI));sp.material.opacity=.60+.34*Math.sin(v*Math.PI);});
    stopMarks.forEach((sp,i)=>{sp.material.opacity=(i===c?.62:.16)+meet*(i===c?.32:.48);});}
  renderer.render(sc,camera);root.dataset.optic='ready';dirty=false
 }
 function loop(now){raf=0;if(!inView||document.hidden)return;if(!isPaused||dirty)render(now,!isPaused);if(!isPaused)raf=requestAnimationFrame(loop)}
 draw=()=>{dirty=true;if(!raf&&inView&&!document.hidden)raf=requestAnimationFrame(loop)};
 function resize(){const w=stage.clientWidth,h=stage.clientHeight;if(!w||!h)return;camera.top=5*h/w;camera.bottom=-camera.top;camera.updateProjectionMatrix();renderer.setSize(w,h,false);resetField();draw()}
 const btn=$('.op-motion');function setPaused(q){isPaused=q;btn.setAttribute('aria-pressed',String(q));btn.setAttribute('aria-label',q?'Play routing animation':'Pause routing animation');btn.title=btn.getAttribute('aria-label');btn.querySelector('path').setAttribute('d',q?'M5 3.5l6.7 4.5L5 12.5z':'M5 3.5v9M11 3.5v9');btn.querySelector('path').setAttribute('fill',q?'currentColor':'none');last=0;draw()}
 btn.addEventListener('click',()=>setPaused(!isPaused));reduced.addEventListener?.('change',e=>setPaused(e.matches));
 stage.addEventListener('pointermove',e=>{if(isPaused||e.pointerType==='touch')return;const r=stage.getBoundingClientRect();pointer.dx=(e.clientX-r.left)/r.width*2-1;pointer.dy=(e.clientY-r.top)/r.height*2-1},{passive:true});stage.addEventListener('pointerleave',()=>{pointer.dx=pointer.dy=0});
 new ResizeObserver(resize).observe(stage);new IntersectionObserver(([e])=>{inView=e.isIntersecting;if(inView){last=0;draw()}else if(raf){cancelAnimationFrame(raf);raf=0}}).observe(root);document.addEventListener('visibilitychange',()=>{if(!document.hidden){last=0;draw()}});canvas.addEventListener('webglcontextlost',e=>{e.preventDefault();inView=false;root.dataset.optic='fallback';btn.hidden=true});setPaused(isPaused);update(null,'');resize()
})();
