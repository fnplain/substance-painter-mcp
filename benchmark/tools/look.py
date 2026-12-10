"""Zoomed, gridded look at a region of a benchmark view.
usage: python3 -I look.py VIEW x0 y0 x1 y1 [zoom] [--traces a.json,b.json] [--out file.png] [--only ref|model]
VIEW is top or bottom. Coordinates are view pixels (829 x 1281). Shows the aligned
reference (CLAHE-enhanced) on the left and the model viewport on the right, same grid.
Traces are drawn in red (closed shapes in magenta) on both panels."""
import cv2,numpy as np,sys,json,os
D=os.path.dirname(os.path.abspath(__file__)); IMG=os.path.join(D,'..','img')
a=sys.argv[1:]; opts={}
while '--traces' in a or '--out' in a or '--only' in a:
    for k in ('--traces','--out','--only'):
        if k in a: i=a.index(k); opts[k]=a[i+1]; del a[i:i+2]
view=a[0]; x0,y0,x1,y1=map(int,a[1:5]); z=float(a[5]) if len(a)>5 else 3.0
out=opts.get('--out','/tmp/look.png')
def enh(im):
    lab=cv2.cvtColor(im,cv2.COLOR_BGR2LAB); lab[...,0]=cv2.createCLAHE(3.0,(8,8)).apply(lab[...,0]); return cv2.cvtColor(lab,cv2.COLOR_LAB2BGR)
traces=[]
for f in opts.get('--traces','').split(','):
    if f: traces+=json.load(open(f))['shapes']
def panel(name):
    im=cv2.imread(os.path.join(IMG,f'{name}_{view}.png'))[y0:y1,x0:x1]
    im=cv2.resize(im,None,fx=z,fy=z,interpolation=cv2.INTER_CUBIC)
    if name=='ref': im=enh(im)
    for s in traces:
        p=np.array([[(x-x0)*z,(y-y0)*z] for x,y in s['points']],np.int32)
        cv2.polylines(im,[p],bool(s.get('closed')),(255,0,255) if s.get('closed') else (0,0,255),1,cv2.LINE_AA)
    pad=40; c=cv2.copyMakeBorder(im,pad,0,pad,0,cv2.BORDER_CONSTANT,value=(20,20,20))
    for gx in range((x0//10+1)*10,x1,10):
        X=int((gx-x0)*z)+pad
        if gx%50==0: cv2.line(c,(X,pad),(X,c.shape[0]),(0,200,255),1); cv2.putText(c,str(gx),(X-12,25),0,0.45,(0,255,255),1)
        else: cv2.line(c,(X,pad-6),(X,pad),(0,160,200),1)
    for gy in range((y0//10+1)*10,y1,10):
        Y=int((gy-y0)*z)+pad
        if gy%50==0: cv2.line(c,(pad,Y),(c.shape[1],Y),(0,200,255),1); cv2.putText(c,str(gy),(2,Y+4),0,0.4,(0,255,255),1)
        else: cv2.line(c,(pad-6,Y),(pad,Y),(0,160,200),1)
    cv2.putText(c,name,(pad+4,pad+18),0,0.6,(0,255,0),2); return c
only=opts.get('--only')
ps=[panel(n) for n in (['ref','model'] if not only else [only])]
img=np.hstack(ps) if len(ps)>1 else ps[0]
cv2.imwrite(out,img); print(out,img.shape)
