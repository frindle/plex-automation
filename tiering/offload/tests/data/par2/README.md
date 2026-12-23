Real PAR2 fixtures for test_par2rec.py. Made with par2cmdline-turbo 1.4.0 (`pip install par2cmdline-turbo`).
The source files are random bytes (Python `random.Random(20260101).randbytes`, sizes in the commands below).
Only the recovery volume is kept (it repeats the Main, file description and checksum packets); the tool's
small index file was dropped.

    cd a && par2 c -s4096  -c4 -n1 set.par2 a1.bin a2.bin a3.bin   # 9000, 20001, 5000 bytes: 3+5+2 slices, exponents 0-3
    cd b && par2 c -s65536 -c2 -f3 -n1 set.par2 b1.bin b2.bin      # 70001, 40000 bytes: 2+1 slices, exponents 3-4
