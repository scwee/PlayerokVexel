use sha2::{Digest, Sha256};
use std::{collections::BTreeMap, env, fs, path::PathBuf};
fn main() {
    println!("cargo:rerun-if-changed=graphql");
    let read = |file: &str| fs::read_to_string(format!("graphql/{file}")).unwrap();
    let manifest: BTreeMap<String, Vec<String>> =
        serde_json::from_str(&read("manifest.json")).unwrap();
    let hashes: BTreeMap<String, String> = serde_json::from_str(&read("persisted.json")).unwrap();
    let mut code = String::from(
        "pub(crate) fn operation(name:&str)->(&'static str,&'static str){match name{\n",
    );
    for (name, files) in &manifest {
        let text = files
            .iter()
            .map(|f| read(f).trim().to_owned())
            .collect::<Vec<_>>()
            .join("\n\n");
        let hash = format!("{:x}", Sha256::digest(&text));
        if let Some(expected) = hashes.get(name) {
            assert_eq!(expected, &hash, "APQ mismatch: {name}");
        }
        code.push_str(&format!("{name:?}=>({text:?},{hash:?}),\n"));
    }
    assert!(hashes.keys().all(|k| manifest.contains_key(k)));
    code.push_str("_=>unreachable!(\"unknown operation\")}}");
    fs::write(
        PathBuf::from(env::var_os("OUT_DIR").unwrap()).join("registry.rs"),
        code,
    )
    .unwrap();
}
