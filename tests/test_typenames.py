from nodecanvas_cli.typenames import TypeNames
from nodecanvas_cli.workspace import Workspace


def test_unity_types_get_their_module(project):
    t = TypeNames(Workspace(project))
    asm = lambda name: t.qualify(name).split(", ")[1]  # noqa: E731
    assert asm("Vector3") == "UnityEngine.CoreModule"
    assert asm("GameObject") == "UnityEngine.CoreModule"
    assert asm("AudioClip") == "UnityEngine.AudioModule"
    assert asm("Rigidbody") == "UnityEngine.PhysicsModule"
    assert asm("Rigidbody2D") == "UnityEngine.Physics2DModule"
    assert asm("Animator") == "UnityEngine.AnimationModule"
    assert t.full("List<Rigidbody>").endswith(
        "[[UnityEngine.Rigidbody, UnityEngine.PhysicsModule, Version=0.0.0.0, Culture=neutral, PublicKeyToken=null]]"
    )


def test_full_preserves_arguments_of_a_serialized_custom_generic(project):
    (project / "Assets/Game/Box.cs").write_text("namespace Demo { public class Box<T> { } }")
    ws = Workspace(project)
    closed = "Demo.Box`1[[System.String, mscorlib, Version=4.0.0.0]]"
    assert ws.schema.find(closed).full_name == "Demo.Box`1"
    assert ws.types.full(closed + ", Assembly-CSharp, Version=0.0.0.0") == closed
