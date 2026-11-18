import sys
d=open(sys.argv[1],'rb').read(); open(sys.argv[2],'wb').write(d+b'WINE\n'); print("fake wine patch")
