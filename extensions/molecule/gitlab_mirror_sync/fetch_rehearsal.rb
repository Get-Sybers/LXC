# frozen_string_literal: true

# Rehearses lxc_gitlab_mirror's gitlab_mirror_fetch.rb without a GitLab: ruby fetch_rehearsal.rb <the program>.
# The parts of GitLab it uses are stood in for by the few classes below, over real git repositories. The one that
# matters, fetch_as_mirror, does what Gitaly's FetchRemote does: a dry-run fetch, then every ref at once, and on a
# conflict of names the same bare "file directory conflict" that names nothing.

require 'base64'
require 'fileutils'
require 'json'
require 'open3'
require 'set'
require 'tmpdir'
require 'uri'

ROOT = Dir.mktmpdir
at_exit { FileUtils.rm_rf(ROOT) }
ENV.update('GIT_CONFIG_NOSYSTEM' => '1', 'HOME' => ROOT, 'GIT_AUTHOR_NAME' => 't', 'GIT_AUTHOR_EMAIL' => 't@invalid',
  'GIT_COMMITTER_NAME' => 't', 'GIT_COMMITTER_EMAIL' => 't@invalid')

def git(dir, *args, stdin: nil)
  out, err, status = Open3.capture3('git', '-C', dir, *args, stdin_data: stdin.to_s)
  raise "git #{args.first}: #{err}" unless status.success?

  out
end

# --- What Rails adds to Ruby, as far as the program uses it
class Integer
  def megabyte = self * 1024 * 1024
  def gigabyte = megabyte * 1024
end

class String
  def last(length) = self[-length, length] || self
  def safe_constantize = Object.const_get(self)
  def present? = !empty?
end

class Hash
  def compact_blank = reject { |_key, value| value.nil? || value.empty? }
end

# --- What it uses of GitLab
module ActiveRecord
  RecordNotFound = Class.new(StandardError)
end

module GRPC
  BadStatus = Class.new(StandardError)
end

module Gitlab
  VERSION = 'rehearsal'

  module Json
    def self.parse(text) = JSON.parse(text)
  end

  module HTTP_V2
    module UrlBlocker
      BlockedUrlError = Class.new(StandardError)

      def self.validate!(url, **)
        raise BlockedUrlError, 'Requests to the local network are not allowed' if url.include?('inside')

        [URI.parse(url), nil]
      end
    end
  end

  module GitalyClient
    def self.long_timeout = 60

    class RemoteService
      def self.exists?(url, resolved_address:) = resolved_address == '' && Dir.exist?(UPSTREAMS.fetch(url, '/nowhere'))
    end
  end

  module Git
    CommandError = Class.new(StandardError)
    Ref = Struct.new(:name, :target)

    class Repository
      attr_reader :dir

      def initialize(dir) = @dir = dir
      def size = 1.5
      def remove = FileUtils.rm_rf(dir)
      def write_ref(path, oid) = git(dir, 'update-ref', path, oid)
      def delete_refs(*names) = names.each { |name| git(dir, 'update-ref', '-d', name) }
      def find_remote_root_ref(url, _authorization) = git(UPSTREAMS.fetch(url), 'symbolic-ref', '--short', 'HEAD').strip
      def branch_names_contains_sha(oid, limit:) = git(dir, 'for-each-ref', "--count=#{limit}", "--contains=#{oid}", 'refs/heads').lines

      def ancestor?(old, new)
        system('git', '-C', dir, 'merge-base', '--is-ancestor', old, new, err: File::NULL)
      end

      def list_refs(prefixes, dynamic_timeout:)
        raise ArgumentError unless dynamic_timeout

        git(dir, 'for-each-ref', '--format=%(refname) %(objectname)', *prefixes).lines.map { |line| Ref.new(*line.split) }
      end
    end
  end
end

class Repository
  REFMAPS = { heads: 'refs/heads/*:refs/heads/*', tags: 'refs/tags/*:refs/tags/*' }.freeze
  Blob = Struct.new(:data)

  attr_reader :raw_repository

  def initialize(dir) = @raw_repository = Gitlab::Git::Repository.new(dir)
  def expire_content_cache = SEEN << :caches
  def root_ref = git(raw_repository.dir, 'symbolic-ref', '--short', 'HEAD').strip
  def change_head(name) = git(raw_repository.dir, 'symbolic-ref', 'HEAD', "refs/heads/#{name}")

  def blob_at(head, path)
    Blob.new(git(raw_repository.dir, 'show', "#{head}:#{path}"))
  rescue RuntimeError
    nil
  end

  def fetch_as_mirror(url, refmap:, forced:, prune:, http_authorization_header:, resolved_address:)
    raise ArgumentError unless forced && resolved_address == ''

    HEADERS << http_authorization_header
    raise Gitlab::Git::CommandError, "13:fetch remote: \"fatal: repository '#{url}' not found\\n\": exit status 128." unless UPSTREAMS.key?(url)

    specs = refmap.map { |map| REFMAPS[map] || map }
    options = %w[--porcelain --dry-run --force --no-write-fetch-head --no-tags] + (prune ? ['--prune'] : [])
    dir = raw_repository.dir
    begin
      changes = git(dir, 'fetch', *options, UPSTREAMS[url], *specs).lines.map { |line| line.chomp[2..].split }
    rescue RuntimeError => e
      raise Gitlab::Git::CommandError, "13:fetch remote: #{e.message.inspect}: exit status 128."
    end
    git(dir, 'fetch', '-q', '--no-tags', '--no-write-fetch-head', UPSTREAMS[url], *changes.map { |_old, new, _ref| new }.uniq.reject { |oid| oid.match?(/\A0+\z/) }) if changes.any?
    begin
      git(dir, 'update-ref', '--stdin', stdin: changes.map { |_old, new, ref| new.match?(/\A0+\z/) ? "delete #{ref}\n" : "update #{ref} #{new}\n" }.join)
    rescue RuntimeError => e
      raise e unless e.message.include?('exists; cannot create')

      raise Gitlab::Git::CommandError, '2:preparing reference update: file directory conflict.'
    end
  end
end

class Project
  ALL = {}

  attr_reader :id, :full_path, :repository

  def initialize(id, full_path)
    @id = id
    @full_path = full_path
    @repository = Repository.new(File.join(ROOT, 'gitlab', id.to_s))
    create_repository
    ALL[id] = self
  end

  def create_repository(force: false, object_format: 'sha1')
    raise ArgumentError if File.exist?(repository.raw_repository.dir) && !force

    system('git', 'init', '-q', '--bare', '-b', 'main', "--object-format=#{object_format}", repository.raw_repository.dir, exception: true)
  end

  def self.find(id) = ALL.fetch(id) { raise ActiveRecord::RecordNotFound }
  def self.last_repository_check_failed = Struct.new(:projects) { def limit(_most) = projects }.new([ALL[2], ALL[9]].compact)
  def ensure_repository = nil
  def after_import = SEEN << :after_import
  def touch(*) = SEEN << :touch
end

class LfsObject
  def self.joins(_table) = self
  def self.where(_conditions) = self
  def self.sum(_column) = 7
end

class ProjectCacheWorker
  def self.perform_async(*) = SEEN << :statistics
end

module Repositories
  class HousekeepingService
    LeaseTaken = Class.new(StandardError)

    def initialize(_project) = nil
    def increment! = SEEN << :housekeeping
    def needed? = true
    def execute = raise(LeaseTaken)
  end
end

module Projects
  module LfsPointers
    class LfsObjectDownloadListService
      LfsObjectDownloadListError = Class.new(StandardError)

      def initialize(_project, _user, params) = LFS.replace(params)

      def each_list_item(&block)
        LFS_HEADERS << LFS[:http_authorization_header]
        raise LfsObjectDownloadListError, "The LFS objects download list couldn't be imported. Error: Forbidden" if LFS_REFUSES.include?(LFS_HEADERS.last)

        LFS_OBJECTS.each(&block)
      end
    end

    class LfsListService < LfsObjectDownloadListService
      def execute = { 'a' => 3, 'b' => 4 }
    end

    class LfsDownloadService
      def initialize(_project, object) = @object = object
      def execute = @object == 'lost' ? { status: :error, message: "LFS file lost: #{TOKEN}" } : { status: :success }
    end
  end
end

TOKEN = 'github_pat_rehearsal'
SEEN = []
HEADERS = []
LFS = {}
LFS_OBJECTS = %w[there lost]
LFS_HEADERS = []
LFS_REFUSES = []
UPSTREAMS = {}
load ARGV.fetch(0)

# --- The rehearsal
$bad = 0
def check(label, got, want)
  $bad += 1 unless got == want
  puts(got == want ? "ok   #{label}" : "BAD  #{label}: got #{got.inspect}, want #{want.inspect}")
end

def upstream(url, name, format: 'sha1')
  dir = File.join(ROOT, 'upstream', name)
  system('git', 'init', '-q', '-b', 'main', "--object-format=#{format}", dir, exception: true)
  UPSTREAMS[url] = dir
end

def commit(dir, text = 'x', file = 'file')
  File.write(File.join(dir, file), text)
  git(dir, 'add', '-A')
  git(dir, 'commit', '-q', '--allow-empty', '-m', text)
  git(dir, 'rev-parse', 'HEAD').strip
end

URL = 'https://github.com/acme/app.git'
MIRROR = GitlabMirrorFetch.new(group: 'mirror', token: TOKEN)
APP = Project.new(1, 'mirror/github.com/acme/app')
Project.new(2, 'someone/else')
SOURCE = upstream(URL, 'app')

def ask(**request)
  SEEN.clear
  JSON.parse(JSON.generate(MIRROR.answer(JSON.generate(request))))
end

def fetch(**more) = ask(do: 'fetch', project_id: 1, url: URL, default_branch: 'main', lfs: 'new', backup_skip_branches: ['bot/*'], **more)
def refs(prefix = 'refs') = git(APP.repository.raw_repository.dir, 'for-each-ref', '--format=%(refname)', prefix).split
def at(ref) = git(APP.repository.raw_repository.dir, 'rev-parse', ref).strip

answer = ask(do: 'check')
check('this GitLab has what is needed; a damaged project of another group is not ours to report', [answer['ok'], answer['unhealthy']], [true, []])
one = commit(SOURCE, 'one')
%w[feature topic bot/x].each { |name| git(SOURCE, 'branch', name) }
git(SOURCE, 'tag', 'v1')
git(SOURCE, 'tag', 'nightly')
git(SOURCE, 'update-ref', 'refs/pull/1/head', one)
answer = fetch
check('first fetch: branches and tags, and nothing else', refs, %w[refs/heads/bot/x refs/heads/feature refs/heads/main refs/heads/topic refs/tags/nightly refs/tags/v1])
check('first fetch: the answer', answer.slice('ok', 'moved', 'kept', 'empty', 'default_branch', 'commit', 'warnings'),
  { 'ok' => true, 'moved' => 6, 'kept' => 0, 'empty' => false, 'default_branch' => 'main', 'commit' => one, 'warnings' => [] })
check('first fetch: GitLab does what follows an import', SEEN, %i[caches after_import touch statistics housekeeping])
check('GitHub is asked with the token', HEADERS.uniq, ["Basic #{Base64.strict_encode64("x-access-token:#{TOKEN}")}"])

answer = fetch
check('nothing new: nothing moves', [answer['moved'], SEEN], [0, [:caches]])

two = commit(SOURCE, 'two')
git(SOURCE, 'tag', '-f', 'nightly')
git(SOURCE, 'branch', '-D', 'feature')
answer = fetch
check('a push comes in, and a branch deleted upstream stays', [answer['moved'], at('main'), refs.include?('refs/heads/feature')], [2, two, true])
check('a tag that moves along a branch needs no backup', answer['kept'], 0)

git(SOURCE, 'commit', '-q', '--amend', '-m', 'rewritten')
git(SOURCE, 'tag', '-f', 'nightly')
git(SOURCE, 'branch', '-f', 'bot/x', commit(SOURCE, 'bot').then { 'HEAD' })
git(SOURCE, 'commit', '-q', '--amend', '-m', 'bot again')
answer = fetch
kept = refs('refs/tags/mirror-backup')
check('an overwritten branch keeps its old tip', kept.map { |ref| ref.split('/').drop(4).join('/') }, %w[heads/main tags/nightly])
check('the old tip is the one that was there', at(kept.first), two)

git(SOURCE, 'branch', '-D', 'topic')
git(SOURCE, 'branch', 'topic/a')
answer = fetch
check('a branch replaced by a directory of branches: the new one is there, the old one is a backup',
  [answer['ok'], refs.include?('refs/heads/topic/a'), refs.include?('refs/heads/topic'), refs('refs/tags/mirror-backup').any? { |ref| ref.end_with?('/heads/topic') }],
  [true, true, false, true])
check('nothing is left of the look at upstream\'s names', refs('refs/mirror-upstream'), [])

tip = commit(SOURCE, "*.bin filter=lfs\n", '.gitattributes')
answer = fetch
check('LFS objects are fetched with the token; a lost one is a warning, without the token in it',
  [answer['ok'], answer['lfs'], answer['warnings'], LFS[:updated_revisions], LFS[:http_authorization_header]],
  [true, 'failed', ['LFS file lost: [token]'], [tip], HEADERS.last])
LFS_OBJECTS.delete('lost')
check('nothing new: LFS is left alone', [fetch['lfs'], LFS_HEADERS.size], ['', 1])
check('what was missed is asked for whole', [fetch(lfs: 'all')['lfs'], LFS[:updated_revisions], LFS_HEADERS.size], ['', nil, 2])
check('LFS files take up room too', fetch['bytes'], (1.5 * 1.megabyte).to_i + 7)
answer = fetch(lfs: 'all', lfs_max_bytes: 6)
check('too much LFS is left where it is', [answer['ok'], answer['lfs'], LFS_HEADERS.size], [true, 'too-large', 2])
check('as much as may be is fetched', fetch(lfs: 'all', lfs_max_bytes: 7)['lfs'], '')

LFS_HEADERS.clear
LFS_REFUSES << HEADERS.last
answer = fetch(lfs: 'all')
check('LFS files that GitHub refuses the token: the history is there, and nobody asks without it',
  [answer['ok'], answer['lfs'], LFS_HEADERS], [true, 'refused', [HEADERS.last]])
check('they are asked for without it once that is allowed', [fetch(lfs: 'all', lfs_without_token: true)['lfs'], LFS_HEADERS.last(2)], ['', [HEADERS.last, nil]])
LFS_REFUSES << nil
check('and are refused all the same when they are not public', fetch(lfs: 'all', lfs_without_token: true)['lfs'], 'refused')

git(SOURCE, 'branch', '-m', 'main', 'trunk')
answer = fetch(default_branch: 'trunk')
check('the default branch follows upstream\'s', [answer['default_branch'], APP.repository.root_ref], %w[trunk trunk])

check('a project outside the mirror is refused', fetch(project_id: 2).slice('ok', 'error'), { 'ok' => false, 'error' => 'someone/else is not a project of mirror' })
check('a deleted project is said to be gone', fetch(project_id: 3)['gone'], true)
check('an address inside the network is refused', fetch(url: 'https://inside.example/a/b.git')['error'], 'Requests to the local network are not allowed')
check('an upstream that is gone is an error with its reason', fetch(url: 'https://github.com/acme/gone.git')['error'].include?('not found'), true)
check('anything else is refused', ask(do: 'push')['ok'], false)

other = 'https://codeberg.org/acme/kept.git'
commit(upstream(other, 'kept'))
Project.new(4, 'mirror/codeberg.org/acme/kept')
answer = fetch(project_id: 4, url: other, default_branch: nil)
check('another host is asked for its default branch, and never gets the token', [answer['default_branch'], HEADERS.last], ['main', ''])
check('whether a repository is there', [ask(do: 'exists', url: other)['exists'], ask(do: 'exists', url: 'https://codeberg.org/no/where.git')['exists'],
  ask(do: 'exists', url: 'https://inside.example/a.git')['exists']], [true, false, false])
newer = 'https://github.com/acme/newer.git'
new_dir = upstream(newer, 'newer', format: 'sha256')
first = commit(new_dir)
Project.new(6, 'mirror/github.com/acme/newer')
answer = fetch(project_id: 6, url: newer)
check('a repository in git\'s SHA-256 format is mirrored in it', [answer['ok'], answer['moved'], answer['commit'], first.length], [true, 1, first, 64])
second = commit(new_dir, 'more')
check('and is updated like any other', fetch(project_id: 6, url: newer).slice('ok', 'moved', 'commit'), { 'ok' => true, 'moved' => 1, 'commit' => second })
upstream('https://github.com/acme/empty.git', 'empty')
Project.new(5, 'mirror/github.com/acme/empty')
check('an empty upstream is said to be empty', fetch(project_id: 5, url: 'https://github.com/acme/empty.git').slice('ok', 'empty', 'moved'), { 'ok' => true, 'empty' => true, 'moved' => 0 })
source = File.read(ARGV.fetch(0))
check('the program has no way to write to an upstream', source.scan(/update_remote_mirror|RemoteMirror|\bpush\b(?!ed| mirroring)/), [])

puts "rehearsal #{$bad.zero? ? 'passed' : 'FAILED'}"
exit($bad.zero? ? 0 : 1)
