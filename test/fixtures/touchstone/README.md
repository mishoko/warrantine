Touchstone's vault, extension and hook creation codes as the Sepolia factory `0x2a8f…a05d` pins them (keccak256 of
each equals the factory's VAULT/EXTENSION/HOOK_CODE_HASH; sha256 in `audits/g0/sepolia-fork/codes.json`). Taken from the
input of Touchstone Reagent's `deployAndPlace` on Sepolia (tx 0x6bb6248ae51c29a34de3babd0e17f71171695fa4a20f4a1ceb590d379860cb49).
Tests use them to deploy fresh vaults through the real factory on a Sepolia fork. MIT (Touchstone).
