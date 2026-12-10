import json
S=[]
def add(pts,kind='seam',note='',closed=False):
    S.append({"points":[[round(x,1),round(y,1)] for x,y in pts],"closed":closed,"kind":kind,"note":note})
import math
def oval(cx,cy,rx,ry,n=12):
    return [(cx+rx*math.cos(2*math.pi*i/n),cy+ry*math.sin(2*math.pi*i/n)) for i in range(n)]
def rrect(x0,y0,x1,y1,r=3):
    pts=[]
    for cx,cy,a0 in ((x1-r,y0+r,-90),(x1-r,y1-r,0),(x0+r,y1-r,90),(x0+r,y0+r,180)):
        for k in range(3):
            a=math.radians(a0+45*k); pts.append((cx+r*math.cos(a),cy+r*math.sin(a)))
    return pts
# --- nose
add([(522,577.5),(522,703.5)],note='radome joint')
add([(545,573),(545,705)],note='radar bulkhead ring frame aft of radome')
add([(582,566),(582,706)],note='frame, front of forward avionics bay')
add([(607,580.5),(647,577),(738,569.5)],note='forward cockpit sill longeron (on modelled line)')
add([(762,560.5),(800,556),(860,551)],note='cockpit sill seam below canopy rail')
add([(582,622),(1050,622)],note='mid longeron fwd fuselage, ends at intake lip')
add([(582,662),(750,662)],note='lower avionics bay door edge')
add([(582,688),(1225,688)],note='lower longeron')
add([(650,585),(650,688)],note='avionics bay door frame')
add([(750,585),(750,700)],note='frame')
add([(842,622),(842,700)],note='frame below cockpit')
add([(877,551),(877,700)],note='frame between cockpits (sill to keel)')
add(oval(710,688,9,4),kind='hatch',note='gun port (right side Mauser)',closed=True)
# --- intake / centre
add([(942,555),(1000,585),(1053,612),(1057,620)],kind='other',note='intake lip / side-plate front edge (model edge)')
add([(1100,575),(1100,688)],note='frame aft of intake lip')
add([(1160,572),(1160,688)],note='frame')
add([(1220,578),(1220,688)],note='frame fwd of main gear bay')
add([(1040,499),(1600,499)],note='upper longeron above wing glove')
for x in (1048,1205,1340,1450,1530):
    add([(x,487),(x,527)],note='spine side panel frame')
add([(1600,440),(1600,535)],note='major frame (fin/engine bay front), upper part')
add([(1600,622),(1600,697)],note='major frame, lower part')
add([(1500,655),(1500,689)],note='lower panel frame')
# --- rear
add([(1600,499),(1888,499)],note='fin root / spine longeron')
for x in (1690,1765,1845):
    add([(x,499),(x,522)],note='rear spine side frame')
add([(1935,545),(1935,598)],note='rear fuselage / nozzle shroud joint (upper)')
add([(1935,616),(1935,650)],note='rear fuselage / nozzle shroud joint (lower)')
add([(1712,618),(1712,668)],note='lower rear frame')
add([(1800,620),(1800,664)],note='lower rear frame')
# --- fin
LE=lambda y:1984-1.494*(y-210)
TE=lambda y:2167-0.7*(y-270)
add([(LE(227)+1,227),(2140,227)],note='fin tip cap seam (ends at tip pod)')
add([(LE(232)+9,232),(LE(405)+9,405)],note='fin leading-edge panel seam')
add([(2050,301),(1922,452),(1888,499)],kind='control',note='rudder hinge line')
add([(2050,301),(2112,348)],kind='control',note='rudder top edge (model mark)')
add([(1888,499),(2007,499)],kind='control',note='rudder bottom gap')
add([(LE(227)+1,227),(2050,301)],note='fin tip panel diagonal')
add([(2099,227),(2050,301)],note='fin tip panel diagonal')
json.dump({"view":"side","region":"fuselage side skin radome to tail + fin skin","shapes":S},open('/mnt/project-files/benchmark/work/traces/side.json','w'),indent=1)
print(len(S))
