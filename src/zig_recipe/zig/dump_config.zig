// SPDX-FileCopyrightText: 2026 Eric Joldasov
// SPDX-License-Identifier: Apache-2.0
//
// Extracts build graph metadata from a Zig 0.17+ binary std.Build.Configuration
// file (produced by `zig build --print-configuration-path`) as JSON on stdout.

const std = @import("std");
const Configuration = std.Build.Configuration;

const UserOptionOut = struct {
    name: []const u8,
    description: []const u8,
    type: []const u8,
    values: ?[]const []const u8 = null,
};

const SystemIntegrationOut = struct {
    name: []const u8,
    enabled: bool,
};

const LibraryUserKind = enum {
    artifact,
    module,
    translate_c,
};

const LibraryUserOut = struct {
    kind: LibraryUserKind,
    name: []const u8,
};

const SystemLibraryOut = struct {
    name: []const u8,
    used_by: LibraryUserOut,
    use_pkg_config: []const u8,
};

const TopLevelStepOut = struct {
    name: []const u8,
    description: []const u8,
    is_default: bool,
};

const PackageOut = struct {
    hash: []const u8,
    dep_prefix: []const u8,
    root_path: []const u8,
};

const ReportOut = struct {
    user_options: []const UserOptionOut,
    system_integrations: []const SystemIntegrationOut,
    system_libraries: []const SystemLibraryOut,
    top_level_steps: []const TopLevelStepOut,
    used_packages: []const PackageOut,
    find_programs: []const []const []const u8,
    has_c_sources: bool,
};

const Walker = struct {
    arena: std.mem.Allocator,
    c: *const Configuration,
    seen_pkgs: std.StringHashMapUnmanaged(void) = .empty,
    used_packages: std.ArrayList(PackageOut) = .empty,
    seen_mods: std.AutoHashMapUnmanaged(u32, void) = .empty,
    seen_steps: std.AutoHashMapUnmanaged(u32, void) = .empty,
    step_queue: std.ArrayList(Configuration.Step.Index) = .empty,
    system_libraries: std.ArrayList(SystemLibraryOut) = .empty,
    find_programs: std.ArrayList([]const []const u8) = .empty,
    has_c_sources: bool = false,

    fn enqueueStep(self: *Walker, step_idx: Configuration.Step.Index) !void {
        const gop = try self.seen_steps.getOrPut(self.arena, @intFromEnum(step_idx));
        if (!gop.found_existing) {
            try self.step_queue.append(self.arena, step_idx);
        }
    }

    fn recordPkg(self: *Walker, pkg_idx: Configuration.Package.Index) !void {
        const pkg = pkg_idx.get(self.c) orelse return;
        const hash = pkg.hash.slice(self.c);
        if (hash.len == 0) return;
        const gop = try self.seen_pkgs.getOrPut(self.arena, hash);
        if (!gop.found_existing) {
            try self.used_packages.append(self.arena, .{
                .hash = hash,
                .dep_prefix = pkg.dep_prefix.slice(self.c),
                .root_path = pkg.root_path.slice(self.c),
            });
        }
    }

    fn recordLazyPath(self: *Walker, lp_idx: Configuration.LazyPath.Index) !void {
        switch (lp_idx.get(self.c)) {
            .source_path => |sp| try self.recordPkg(sp.owner),
            .relative, .generated => {},
        }
    }

    fn recordOptLazyPath(self: *Walker, maybe_lp: ?Configuration.LazyPath.Index) !void {
        if (maybe_lp) |lp| try self.recordLazyPath(lp);
    }

    fn recordLazyPaths(self: *Walker, paths: []const Configuration.LazyPath.Index) !void {
        for (paths) |lp| try self.recordLazyPath(lp);
    }

    fn recordNamedPaths(self: *Walker, entries: anytype) !void {
        for (entries) |entry| try self.recordLazyPath(entry.path);
    }

    fn walkIncludeDirs(self: *Walker, include_dirs: anytype) !void {
        for (0..include_dirs.len) |i| {
            switch (include_dirs.get(self.c.extra, i)) {
                .path,
                .path_system,
                .path_after,
                .framework_path,
                .framework_path_system,
                .embed_path,
                => |lp| try self.recordLazyPath(lp),
                .config_header_step => |ch_idx| try self.enqueueStep(ch_idx),
            }
        }
    }

    fn walkModule(self: *Walker, mod_idx: Configuration.Module.Index, owner: LibraryUserOut) !void {
        const gop = try self.seen_mods.getOrPut(self.arena, @intFromEnum(mod_idx));
        if (gop.found_existing) return;

        const mod = mod_idx.get(self.c);
        try self.recordPkg(mod.owner);
        try self.recordOptLazyPath(mod.root_source_file.unwrap());
        try self.recordLazyPaths(mod.lib_paths.slice);
        try self.walkIncludeDirs(mod.include_dirs);

        for (0..mod.link_objects.len) |i| {
            switch (mod.link_objects.get(self.c.extra, i)) {
                .system_lib => |sl_idx| {
                    const sl = sl_idx.get(self.c);
                    try self.system_libraries.append(self.arena, .{
                        .name = sl.name.slice(self.c),
                        .used_by = owner,
                        .use_pkg_config = @tagName(sl.flags.use_pkg_config),
                    });
                },
                .c_source_file => |csf_idx| {
                    self.has_c_sources = true;
                    try self.recordLazyPath(csf_idx.get(self.c).file);
                },
                .c_source_files => |csfs_idx| {
                    self.has_c_sources = true;
                    try self.recordLazyPath(csfs_idx.get(self.c).root);
                },
                .static_path, .assembly_file => |lp| try self.recordLazyPath(lp),
                .win32_resource_file => |rc_idx| try self.recordLazyPath(rc_idx.get(self.c).file),
                .other_step => |other_idx| try self.enqueueStep(other_idx),
            }
        }

        if (mod.import_table != .invalid) {
            const table = mod.import_table.get(self.c);
            for (table.imports.mal.items(.name), table.imports.mal.items(.module)) |name, sub_mod| {
                try self.walkModule(sub_mod, .{ .kind = .module, .name = name.slice(self.c) });
            }
        }
    }

    fn walkCompile(self: *Walker, comp: Configuration.Step.Compile) !void {
        try self.walkModule(comp.root_module, .{
            .kind = .artifact,
            .name = comp.root_name.slice(self.c),
        });
        try self.recordOptLazyPath(comp.linker_script.value);
        try self.recordOptLazyPath(comp.version_script.value);
        try self.recordOptLazyPath(comp.zig_lib_dir.value);
        try self.recordOptLazyPath(comp.libc_file.value);
        try self.recordOptLazyPath(comp.win32_manifest.value);
        try self.recordOptLazyPath(comp.win32_module_definition.value);
        try self.recordOptLazyPath(comp.entitlements.value);
    }

    fn walkTranslateC(
        self: *Walker,
        step_name: []const u8,
        tc: Configuration.Step.TranslateC,
    ) !void {
        self.has_c_sources = true;
        try self.recordLazyPath(tc.src_path);
        try self.walkIncludeDirs(tc.include_dirs);
        for (tc.system_libs.slice) |sl_idx| {
            const sl = sl_idx.get(self.c);
            try self.system_libraries.append(self.arena, .{
                .name = sl.name.slice(self.c),
                .used_by = .{ .kind = .translate_c, .name = step_name },
                .use_pkg_config = @tagName(sl.flags.use_pkg_config),
            });
        }
    }

    fn walkRun(self: *Walker, run: Configuration.Step.Run) !void {
        try self.recordOptLazyPath(run.cwd.value);
        if (run.producer.value) |p| try self.enqueueStep(p);
        for (run.args.slice) |arg_idx| {
            const arg = arg_idx.get(self.c);
            try self.recordOptLazyPath(arg.path.value);
            if (arg.producer.value) |p| try self.enqueueStep(p);
        }
        try self.recordNamedPaths(run.preopens.slice);
        try self.recordLazyPaths(run.file_inputs.slice);
        switch (run.stdin.u) {
            .lazy_path => |lp| try self.recordLazyPath(lp),
            .none, .bytes => {},
        }
        try self.recordOptLazyPath(run.expect_stdout_snapshot.value);
        try self.recordOptLazyPath(run.expect_stderr_snapshot.value);
    }

    fn walkStep(self: *Walker, step_idx: Configuration.Step.Index) !void {
        const step = step_idx.ptr(self.c);
        try self.recordPkg(step.owner);
        for (step.deps.slice(self.c)) |dep_idx| try self.enqueueStep(dep_idx);

        switch (step.extended.get(self.c.extra)) {
            .compile => |comp| try self.walkCompile(comp),
            .translate_c => |tc| try self.walkTranslateC(step.name.slice(self.c), tc),
            .run => |run| try self.walkRun(run),
            .write_file => |wf| {
                for (wf.copies.slice) |cp| try self.recordLazyPath(cp.src_file);
                for (wf.directories.slice) |dir| try self.recordLazyPath(dir.src_path);
                try self.recordOptLazyPath(wf.mutate_path.value);
            },
            .update_source_files => |usf| {
                for (usf.copies.slice) |cp| try self.recordLazyPath(cp.src_file);
            },
            .options => |opts| {
                try self.recordNamedPaths(opts.files.slice);
                try self.recordNamedPaths(opts.directories.slice);
                try self.recordNamedPaths(opts.untracked_paths.slice);
            },
            .obj_copy => |oc| {
                try self.recordLazyPath(oc.input_file);
                for (oc.add_section.slice) |sec| try self.recordLazyPath(sec.file_path);
            },
            .check_file => |cf| try self.recordLazyPath(cf.file),
            .config_header => |ch| try self.recordOptLazyPath(ch.template_file.value),
            .fmt => |f| {
                try self.recordLazyPaths(f.paths.slice);
                try self.recordLazyPaths(f.exclude_paths.slice);
            },
            .find_program => |fp| {
                var names: std.ArrayList([]const u8) = .empty;
                for (fp.names.slice(self.c)) |s| try names.append(self.arena, s.slice(self.c));
                try self.find_programs.append(self.arena, names.items);
            },
            .install_file => |inf| try self.recordLazyPath(inf.source),
            .install_dir => |ind| try self.recordLazyPath(ind.source_dir),
            .fail, .install_artifact, .top_level => {},
        }
    }
};

pub fn main(init: std.process.Init) !void {
    const arena = init.arena.allocator();
    const io = init.io;

    const args = try init.minimal.args.toSlice(arena);
    if (args.len < 2) {
        std.process.fatal("usage: dump_config <path-to-configuration> [step-name...]", .{});
    }

    const file = try std.Io.Dir.cwd().openFile(io, args[1], .{});
    defer file.close(io);

    const c = try Configuration.loadFile(arena, io, file);

    var user_options: std.ArrayList(UserOptionOut) = .empty;
    for (c.available_options) |opt| {
        var values: ?[]const []const u8 = null;
        if (opt.enum_options.unwrap()) |sl| {
            var vals: std.ArrayList([]const u8) = .empty;
            for (sl.slice(&c)) |s| {
                try vals.append(arena, s.slice(&c));
            }
            values = vals.items;
        }
        try user_options.append(arena, .{
            .name = opt.name.slice(&c),
            .description = opt.description.slice(&c),
            .type = @tagName(opt.type),
            .values = values,
        });
    }

    var system_integrations: std.ArrayList(SystemIntegrationOut) = .empty;
    for (c.system_integrations) |si| {
        try system_integrations.append(arena, .{
            .name = si.name.slice(&c),
            .enabled = si.status == .enabled,
        });
    }

    var top_level_steps: std.ArrayList(TopLevelStepOut) = .empty;
    var top_level_by_name: std.StringHashMapUnmanaged(Configuration.Step.Index) = .empty;
    for (c.steps, 0..) |step, i| {
        const step_idx: Configuration.Step.Index = @enumFromInt(i);
        switch (step.extended.get(c.extra)) {
            .top_level => |tl| {
                if (step.owner == .root) {
                    const name = step.name.slice(&c);
                    try top_level_steps.append(arena, .{
                        .name = name,
                        .description = tl.description.slice(&c),
                        .is_default = step_idx == c.default_step,
                    });
                    try top_level_by_name.put(arena, name, step_idx);
                }
            },
            else => {},
        }
    }

    var walker: Walker = .{ .arena = arena, .c = &c };
    for (c.path_deps) |pd| {
        if (pd.pkg.unwrap()) |pkg_idx| try walker.recordPkg(pkg_idx);
    }

    if (args.len > 2) {
        for (args[2..]) |step_name| {
            const idx = top_level_by_name.get(step_name) orelse
                std.process.fatal("unknown top-level step: {s}", .{step_name});
            try walker.enqueueStep(idx);
        }
    } else if (c.steps.len > 0) {
        try walker.enqueueStep(c.default_step);
    }

    var q_i: usize = 0;
    while (q_i < walker.step_queue.items.len) : (q_i += 1) {
        try walker.walkStep(walker.step_queue.items[q_i]);
    }

    const report: ReportOut = .{
        .user_options = user_options.items,
        .system_integrations = system_integrations.items,
        .system_libraries = walker.system_libraries.items,
        .top_level_steps = top_level_steps.items,
        .used_packages = walker.used_packages.items,
        .find_programs = walker.find_programs.items,
        .has_c_sources = walker.has_c_sources,
    };

    var buf: [4096]u8 = undefined;
    var stdout_writer = std.Io.File.stdout().writer(io, &buf);
    try stdout_writer.interface.print("{f}\n", .{std.json.fmt(report, .{})});
    try stdout_writer.interface.flush();
}
