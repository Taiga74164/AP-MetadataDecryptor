# AP-MetadataDecryptor
Decrypts `global-metadata.dat` from Azure Promilia.

It locates the `DecryptChunk` routine inside the game's `GameAssembly.dll` and emulates it, so it works on any build without hardcoding the obfuscation table. On a new game version, just rerun it against the new DLL.

## Usage

Standalone exe (no Python needed), from [Releases](../../releases):
```
AP-MetadataDecryptor.exe <GameAssembly.dll> <global-metadata.dat> <output.dat>
```

Or from source:
```
pip install -r requirements.txt
python decrypt.py <GameAssembly.dll> <global-metadata.dat> <output.dat>
```
