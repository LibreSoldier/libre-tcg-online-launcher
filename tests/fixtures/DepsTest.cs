using BepInEx;
[BepInPlugin("t.deps", "Deps Test", "0.0.1")]
[BepInDependency("libre.support", "1.1.0")]
[BepInDependency("hard.mod")]
[BepInDependency("soft.mod", BepInDependency.DependencyFlags.SoftDependency)]
public class P : BaseUnityPlugin { }
