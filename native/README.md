# pcb-router-native

Optional Rust implementation of the A* search and reachability tests in
[pcb-router](https://github.com/embeddedci-com/pcb-router). Install both packages with
`pip install "pcb-router[native]"` and run `pcb-router --version` to check which backend is active.

Version 0.1.1 implements ABI 2, including the return-path cost for layer changes in
pcb-router 0.1.3. The router falls back to Numba when the installed extension has
an incompatible ABI. Set `PCBROUTE_NATIVE=0` to select Numba explicitly.
