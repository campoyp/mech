REALITY_ETH = "0x79e32aE03fb27B07C89c0c568F80287C01ca2E57"
OMEN_SUBGRAPH_URL = "https://api.thegraph.com/subgraphs/name/protofire/omen-xdai"

ANSWER_YES     = "0x0000000000000000000000000000000000000000000000000000000000000001"
ANSWER_NO      = "0x0000000000000000000000000000000000000000000000000000000000000000"
ANSWER_INVALID = "0xffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"

REALITY_ETH_ABI = [
    {"inputs":[{"name":"question_id","type":"bytes32"},{"name":"answer","type":"bytes32"},{"name":"max_previous","type":"uint256"}],"name":"submitAnswer","outputs":[],"stateMutability":"payable","type":"function"},
    {"inputs":[{"name":"question_id","type":"bytes32"}],"name":"getFinalAnswer","outputs":[{"name":"","type":"bytes32"}],"stateMutability":"view","type":"function"},
    {"inputs":[{"name":"question_id","type":"bytes32"}],"name":"getBond","outputs":[{"name":"","type":"uint256"}],"stateMutability":"view","type":"function"},
    {"inputs":[{"name":"question_id","type":"bytes32"}],"name":"getFinalizeTS","outputs":[{"name":"","type":"uint32"}],"stateMutability":"view","type":"function"},
    {"anonymous":False,"inputs":[{"indexed":True,"name":"question_id","type":"bytes32"},{"indexed":True,"name":"user","type":"address"},{"indexed":False,"name":"answer","type":"bytes32"},{"indexed":False,"name":"bond","type":"uint256"},{"indexed":False,"name":"ts","type":"uint256"},{"indexed":False,"name":"is_commitment","type":"bool"}],"name":"LogNewAnswer","type":"event"},
]